"""Live alpha-source probe: per-bin implied probability vs orderbook mid.

Sprint 5 Day 7 Task 3. The (b)+(c) thesis is that B-prefix range bins
should price at the external-implied probability, and edges exist when
the market disagrees with what consensus Binance + Coinbase + recent
realized vol implies.

This probe runs the experiment LIVE against currently-active KXBTC
B-prefix bins:

  1. Use Binance's last 30 minutes of 1-min closes to estimate
     annualized realized vol (sigma).
  2. Use Coinbase's latest 1-min close as the spot estimate
     (Coinbase IS a BRTI constituent; closer to settlement than
     Binance alone).
  3. For each active B-prefix bin in the most-traded event, fetch
     the live orderbook, extract yes_bid / yes_ask, compute
     yes_mid = (yes_bid + yes_ask) / 2.
  4. Compute implied_prob = P(floor <= S_T < cap | spot, sigma, tau).
  5. Edge in cents = implied_prob * 100 - yes_mid_cents.
  6. Print the bins ranked by abs(edge), filtered to bins with
     bid + ask both present.

Read-only: no order placement, no captures, no writes.

What we expect to see if there's a real alpha source:
  - A handful of bins (especially mid-distance from spot, where
    market makers may misprice the tail) with edges of 3-10c.
  - Edges should NOT cluster uniformly (would suggest the market is
    just mispriced systematically; more likely our model is wrong).
  - Edges should correlate with bin position relative to spot (the
    model's primary signal).

What we expect if there's no edge:
  - All bins price at +/- 1-2c of the implied probability (within
    market-maker spread). The market is doing its job.

Either outcome is informative. NEGATIVE edge findings still help
size the next experiment (e.g., longer horizon, regime-conditional
vol, alternative external).

Usage:
    uv run python scripts/probe_alpha_source.py
    uv run python scripts/probe_alpha_source.py --vol-lookback-minutes 60
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.auth import KalshiSigner
from phantom.backtest.loaders.binance_historical import read_klines
from phantom.config import load
from phantom.kalshi.discovery import list_active_markets
from phantom.kalshi.rest import KalshiREST
from phantom.signals.realized_vol import realized_volatility
from phantom.strategy.bin_probability import (
    bin_implied_probability,
    edge_cents,
)


def _ob_to_best(orderbook_fp: dict) -> tuple[float | None, float | None]:
    """Extract (best_yes_bid, best_yes_ask) from one bin's orderbook_fp block.

    Same shape as scripts/probe_bprefix_arb.py uses.
    """
    yes_levels = orderbook_fp.get("yes_dollars") or []
    no_levels = orderbook_fp.get("no_dollars") or []

    yes_bid: float | None = None
    for entry in yes_levels:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                p = float(entry[0])
                if yes_bid is None or p > yes_bid:
                    yes_bid = p
            except (TypeError, ValueError):
                continue

    no_bid: float | None = None
    for entry in no_levels:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                p = float(entry[0])
                if no_bid is None or p > no_bid:
                    no_bid = p
            except (TypeError, ValueError):
                continue

    yes_ask = 1.0 - no_bid if no_bid is not None else None
    return yes_bid, yes_ask


def _close_time_to_seconds(iso: str) -> float | None:
    """Seconds from now until the market close. None on parse failure."""
    s = iso[:-1] + "+00:00" if iso.endswith("Z") else iso
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    return (dt - now).total_seconds()


def _estimate_btc_state(
    binance_db: Path,
    vol_lookback_minutes: int,
) -> tuple[float, float] | None:
    """Return (spot_usd, annualized_vol) from the local Binance cache.

    Uses the last N minutes of 1-min closes from data/binance.duckdb.
    Returns None if the cache has insufficient recent data.
    """
    if not binance_db.is_file():
        print(f"  Binance cache not found at {binance_db}", file=sys.stderr)
        return None
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    lookback_ms = (vol_lookback_minutes + 5) * 60_000
    conn = duckdb.connect(str(binance_db), read_only=True)
    try:
        bars = read_klines(
            conn, "BTCUSDT",
            now_ms - lookback_ms, now_ms,
            interval="1m",
        )
    finally:
        conn.close()
    if len(bars) < 10:
        print(
            f"  Binance cache has only {len(bars)} bars in last "
            f"{vol_lookback_minutes}min - need to refresh the cache "
            f"(run scripts/backfill_binance.py with recent range).",
            file=sys.stderr,
        )
        return None
    closes = [b.close_price for b in bars]
    sigma = realized_volatility(closes, interval_seconds=60)
    if sigma is None:
        return None
    return closes[-1], sigma


async def probe_event(
    rest: KalshiREST,
    event_ticker: str,
    spot: float,
    sigma: float,
) -> None:
    """Fetch every bin's orderbook + compute implied probability + edge."""
    cands = await list_active_markets(rest, series_ticker="KXBTC", limit=200)
    bins = [c for c in cands if c.ticker.startswith(event_ticker + "-B")]
    if not bins:
        print(f"No active B-prefix bins for event {event_ticker}")
        return

    # Sort by floor for printing
    bins_sorted = sorted(bins, key=lambda c: c.floor_strike or 0.0)
    # Pick the first bin to read its close_time
    seconds_to_close = _close_time_to_seconds(bins_sorted[0].close_time)
    if seconds_to_close is None or seconds_to_close <= 0:
        print(f"  Event {event_ticker} close_time unparseable or in past")
        return

    print(f"\n=== Event {event_ticker} ===")
    print(f"  spot:    ${spot:,.2f}")
    print(f"  sigma:   {sigma:.4f} (annualized)")
    print(f"  to close: {seconds_to_close / 60:.1f} min")
    print(f"  bins:    {len(bins_sorted)}")
    print()

    edges: list[tuple[str, float, float, float, float, float, float]] = []
    for c in bins_sorted:
        if c.floor_strike is None or c.cap_strike is None:
            continue
        try:
            raw = await rest._request("GET", f"/markets/{c.ticker}/orderbook")
        except Exception as exc:
            print(f"  error {c.ticker}: {exc}")
            continue
        ob = raw.get("orderbook_fp") if isinstance(raw, dict) else None
        if not isinstance(ob, dict):
            continue
        yb, ya = _ob_to_best(ob)
        if yb is None or ya is None:
            continue
        yes_mid = (yb + ya) / 2.0
        implied = bin_implied_probability(
            spot=spot,
            floor=c.floor_strike,
            cap=c.cap_strike,
            seconds_to_close=seconds_to_close,
            annualized_vol=sigma,
        )
        edge = edge_cents(
            implied_probability=implied,
            orderbook_mid_cents=round(yes_mid * 100),
        )
        edges.append((
            c.ticker, c.floor_strike, c.cap_strike,
            yb, ya, implied, edge,
        ))

    # Filter to bins with non-zero implied prob (close to spot)
    interesting = [e for e in edges if e[5] >= 0.001]
    if not interesting:
        print("  No bins with implied probability >= 0.1% (all very far from spot).")
        return

    interesting.sort(key=lambda e: -abs(e[6]))
    print(
        f"  {'ticker':40} {'floor':>8} {'cap':>8} "
        f"{'yes_bid':>7} {'yes_ask':>7} {'implied':>7} {'edge':>6}"
    )
    for ticker, floor, cap, yb, ya, implied, edge in interesting[:30]:
        marker = "*" if abs(edge) >= 2.0 else " "
        print(
            f"  {marker}{ticker:<39} ${floor:>7,.0f} ${cap:>7,.0f} "
            f"{yb:>7.4f} {ya:>7.4f} {implied:>7.4f} {edge:>+6.2f}c"
        )

    n_edge = sum(1 for e in interesting if abs(e[6]) >= 2.0)
    n_buyable = sum(1 for e in interesting if e[6] >= 2.0)
    n_sellable = sum(1 for e in interesting if e[6] <= -2.0)
    print()
    print(f"  Bins with |edge| >= 2c: {n_edge} of {len(interesting)} "
          f"(buy={n_buyable}, sell={n_sellable})")
    if interesting:
        max_edge = max(interesting, key=lambda e: abs(e[6]))
        print(
            f"  Largest |edge|: {max_edge[0]} "
            f"({max_edge[6]:+.2f}c, implied={max_edge[5]:.4f}, "
            f"mid={(max_edge[3] + max_edge[4]) / 2:.4f})"
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--binance-db", type=Path, default=Path("data/binance.duckdb"),
        help="Path to Binance 1m cache (default data/binance.duckdb)",
    )
    p.add_argument(
        "--vol-lookback-minutes", type=int, default=30,
        help="How many minutes of 1m bars to use for realized vol "
             "(default 30; needs at least 10 bars).",
    )
    return p.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    state = _estimate_btc_state(args.binance_db, args.vol_lookback_minutes)
    if state is None:
        return 2
    spot, sigma = state
    print(f"spot=${spot:,.2f}  sigma={sigma:.4f} (annualized, "
          f"from last {args.vol_lookback_minutes}min Binance)")

    settings = load()
    signer = KalshiSigner(
        settings.kalshi_api_key_id, settings.private_key_pem(),
    )
    async with KalshiREST(settings.rest_base, signer) as rest:
        # Find the active KXBTC event with the most B-prefix bins.
        cands = await list_active_markets(
            rest, series_ticker="KXBTC", limit=200,
        )
        by_event: dict[str, int] = defaultdict(int)
        for c in cands:
            if "-B" in c.ticker:
                event_key = "-".join(c.ticker.split("-")[:-1])
                by_event[event_key] += 1
        if not by_event:
            print("NO ACTIVE B-PREFIX EVENTS")
            return 1
        top_event = max(by_event.items(), key=lambda x: x[1])[0]
        await probe_event(rest, top_event, spot, sigma)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
