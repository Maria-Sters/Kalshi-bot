"""Backtest the short-term crypto edge screen against REAL Kalshi settlement.

Step 3 -- the validate-first gate. Replays the discover_crypto_markets.py screen
over backfilled settled markets: walking each market's trades, recompute the
model edge (threshold log-normal vs the trade price, after Kalshi fees); on the
FIRST trade whose fee-adjusted edge clears the threshold, "enter" and settle
against Kalshi's REAL `result`. No proxy contamination -- the outcome is Kalshi's
own 60s-BRTI settlement.

Spot/vol come from the real settle path itself: each 15-min market's
``expiration_value`` is the true 60s-BRTI settle, so the series of 15M
expiration_values is a real BTC/ETH/XRP price path at 15-minute resolution. For a
market: spot = the last settle strictly before its open; vol = annualized
realized vol of the trailing settles. (Approximation: spot is held at the
market's open value -- the live screen would re-read real-time spot intra-market.
That makes this CONSERVATIVE-ish for a first verdict; upgrade to 1m Coinbase spot
only if this shows promise.)

Entry is at the observed trade price (taker fill); spread/slippage are NOT
modeled, so any edge here is an OPTIMISTIC upper bound. If it loses after fees
even optimistically, the real thing loses worse.

Run:
    uv run python scripts/backtest_crypto_short.py --min-edge 0.08 --split
"""
from __future__ import annotations

import argparse
import sys
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import duckdb

from phantom.signals.realized_vol import realized_volatility
from phantom.strategy.bin_probability import threshold_implied_probability

WINDOW_SECONDS = {"15M": 900, "1H": 3600}
VOL_LOOKBACK = 30  # trailing 15M settles for the vol estimate


def _fee(price: float) -> float:
    """Kalshi fee (7*p*(1-p) cents) as a probability fraction."""
    p = min(max(price, 0.01), 0.99)
    return max(0.01, 7.0 * p * (1.0 - p)) / 100.0


@dataclass(slots=True)
class Fill:
    asset: str
    freq: str
    action: str
    entry: float
    edge: float
    result_yes: bool
    pnl_per_dollar: float


class SettlePath:
    """Real BRTI settle path for one asset, from its 15M expiration_values."""

    def __init__(self, settles: list[tuple[int, float]]) -> None:
        settles.sort()
        self.ts = [s[0] for s in settles]
        self.px = [s[1] for s in settles]

    def spot_before(self, t_ms: int) -> float | None:
        i = bisect_right(self.ts, t_ms) - 1
        return self.px[i] if i >= 0 else None

    def vol_before(self, t_ms: int) -> float | None:
        i = bisect_right(self.ts, t_ms)
        closes = self.px[max(0, i - VOL_LOOKBACK):i]
        if len(closes) < 10:
            return None
        return realized_volatility(closes, interval_seconds=900, min_samples=10)


def _settle_paths(markets: list[dict]) -> dict[str, SettlePath]:
    by_asset: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for m in markets:
        if m["freq"] == "15M" and m["expiration_value"] is not None and m["close_ms"]:
            by_asset[m["asset"]].append((m["close_ms"], m["expiration_value"]))
    return {a: SettlePath(s) for a, s in by_asset.items()}


def _first_qualifying_fill(
    m: dict, trades: list[tuple[int, float]], spot: float, vol: float, min_edge: float,
) -> Fill | None:
    """Walk trades; the first whose fee-adjusted edge clears min_edge is the entry."""
    direction = "above" if "greater" in m["strike_type"] else "below"
    for ts, price in trades:
        s2c = m["close_ms"] - ts
        if s2c <= 0 or not 0.0 < price < 1.0:
            continue
        model_p = threshold_implied_probability(
            spot=spot, threshold=m["strike_usd"], seconds_to_close=s2c,
            annualized_vol=vol, direction=direction,
        )
        yes_edge = model_p - price - _fee(price)
        no_edge = price - model_p - _fee(1.0 - price)
        action, edge = ("BUY_YES", yes_edge) if yes_edge >= no_edge else ("BUY_NO", no_edge)
        if edge < min_edge:
            continue
        result_yes = m["result"] == "yes"
        entry = price if action == "BUY_YES" else 1.0 - price
        won = result_yes if action == "BUY_YES" else not result_yes
        payoff = (1.0 if won else 0.0) - entry - _fee(entry)
        return Fill(
            asset=m["asset"], freq=m["freq"], action=action, entry=entry,
            edge=edge, result_yes=result_yes, pnl_per_dollar=payoff / max(entry, 0.01),
        )
    return None


def _summarize(label: str, fills: list[Fill]) -> None:
    if not fills:
        print(f"  [{label}] 0 fills")
        return
    n = len(fills)
    wins = sum(1 for f in fills if f.pnl_per_dollar > 0)
    mean_pnl = sum(f.pnl_per_dollar for f in fills) / n
    print(f"  [{label}] n={n}  win={wins / n:.1%}  mean PnL/$={mean_pnl:+.4f}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backtest short-term crypto edge vs real settlement.")
    p.add_argument("--db", type=Path, default=Path("data/kxcrypto_short.duckdb"))
    p.add_argument("--min-edge", type=float, default=0.08)
    p.add_argument("--split", action="store_true", help="Also print in/out-of-sample halves.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.db.is_file():
        print(f"ERROR: db not found at {args.db}", file=sys.stderr)
        return 2
    con = duckdb.connect(str(args.db), read_only=True)
    cols = ["ticker", "asset", "freq", "strike_type", "strike_usd", "close_ms",
            "result", "expiration_value"]
    markets = [
        dict(zip(cols, r, strict=True))
        for r in con.execute(
            f"SELECT {','.join(cols)} FROM markets WHERE result IN ('yes','no') "
            "AND strike_usd IS NOT NULL"
        ).fetchall()
    ]
    trades_by_ticker: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for tk, ts, px in con.execute(
        "SELECT ticker, ts_ms, yes_price FROM trades ORDER BY ticker, ts_ms"
    ).fetchall():
        trades_by_ticker[tk].append((int(ts), float(px)))
    con.close()

    paths = _settle_paths(markets)
    fills: list[Fill] = []
    n_eval = 0
    for m in markets:
        path = paths.get(m["asset"])
        if path is None:
            continue
        window = WINDOW_SECONDS.get(m["freq"])
        if window is None:
            continue
        open_ms = m["close_ms"] - window * 1000
        spot = path.spot_before(open_ms)
        vol = path.vol_before(open_ms)
        if spot is None or vol is None or vol <= 0:
            continue
        n_eval += 1
        fill = _first_qualifying_fill(
            m, trades_by_ticker.get(m["ticker"], []), spot, vol, args.min_edge,
        )
        if fill is not None:
            fills.append(fill)

    print(f"\nMarkets with result+strike: {len(markets)}  evaluable (spot+vol): {n_eval}")
    print(f"Surfaced (edge >= {args.min_edge:.0%}, first qualifying trade): {len(fills)}")
    print("\n*** Entry at observed trade price; spread/slippage NOT modeled, so")
    print("*** this is an OPTIMISTIC upper bound. Real settlement (no proxy).\n")
    _summarize("ALL", fills)
    for asset in sorted({f.asset for f in fills}):
        for freq in ("15M", "1H"):
            sub = [f for f in fills if f.asset == asset and f.freq == freq]
            if sub:
                _summarize(f"{asset} {freq}", sub)
    if args.split and fills:
        mid = len(fills) // 2
        _summarize("first half", fills[:mid])
        _summarize("second half (OOS)", fills[mid:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
