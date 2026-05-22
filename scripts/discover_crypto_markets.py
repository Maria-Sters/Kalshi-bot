"""Discover Kalshi crypto threshold markets (read-only, keyless).

Step 1 of the longer-timeframe crypto value-trader. Kalshi's "Bitcoin/ETH price
range" markets are SINGLE-SIDED THRESHOLD contracts: each market is either
``strike_type=greater`` (YES iff settle >= ``floor_strike``) or
``strike_type=less`` (YES iff settle <= ``cap_strike``). An *event* groups many
strikes for one settlement time; a "range" view is the strip across strikes.

Settlement = 60-second average of CF Benchmarks' BRTI vs the strike (per the
market ``rules_primary``). Settled markets expose ``result`` + ``expiration_value``,
so historical truth is REAL (not a Binance proxy) — the basis for an honest
longer-horizon backtest later.

This lists OPEN crypto markets across the candidate series, derives each one's
horizon from time-to-close (so a mislabeled series still classifies correctly),
and reports the tradeable daily+ universe. Prices use Kalshi's ``_dollars``
schema (0.27 == 27c == 27% implied).

Run (read-only, no API key needed):
    uv run python scripts/discover_crypto_markets.py
    uv run python scripts/discover_crypto_markets.py --min-liquidity 50 --horizons weekly,monthly
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2/markets"

# Confirmed + candidate crypto series roots. Horizon is derived from close_time,
# not the ticker, so an unknown/mislabeled series still classifies correctly.
DEFAULT_SERIES = [
    "KXBTC", "KXBTCD", "KXBTCW", "KXBTCMAXY", "KXBTCY",
    "KXETH", "KXETHD", "KXETHW", "KXETHMAXY", "KXETHY",
    "KXSOL", "KXSOLD", "KXSOLW",
]
HORIZON_ORDER = ["intraday", "daily", "weekly", "monthly", "quarterly+"]


@dataclass(slots=True)
class CryptoMarket:
    ticker: str
    series: str
    title: str
    sub_title: str
    strike_type: str
    strike_usd: float | None
    close_time: str
    days_to_close: float
    horizon: str
    yes_bid: float
    yes_ask: float
    open_interest: float


def _to_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _days_to_close(close_iso: str, now_s: float) -> float:
    if not close_iso:
        return 0.0
    try:
        dt = datetime.fromisoformat(close_iso.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (dt.timestamp() - now_s) / 86400.0


def _horizon(days: float) -> str:
    if days < 1.0:
        return "intraday"
    if days < 2.0:
        return "daily"
    if days < 10.0:
        return "weekly"
    if days < 45.0:
        return "monthly"
    return "quarterly+"


def _parse_market(m: dict, series: str, now_s: float) -> CryptoMarket:
    strike_type = str(m.get("strike_type", ""))
    raw_strike = m.get("floor_strike") if strike_type == "greater" else m.get("cap_strike")
    days = _days_to_close(str(m.get("close_time", "")), now_s)
    return CryptoMarket(
        ticker=str(m.get("ticker", "")),
        series=series,
        title=str(m.get("title", "")).strip(),
        sub_title=str(m.get("yes_sub_title", "")).strip(),
        strike_type=strike_type,
        strike_usd=_to_float(raw_strike) if raw_strike is not None else None,
        close_time=str(m.get("close_time", "")),
        days_to_close=days,
        horizon=_horizon(days),
        yes_bid=_to_float(m.get("yes_bid_dollars")),
        yes_ask=_to_float(m.get("yes_ask_dollars")),
        open_interest=_to_float(m.get("open_interest_fp")),
    )


def fetch_series(
    client: httpx.Client, series: str, now_s: float, max_pages: int,
) -> list[CryptoMarket]:
    """Page through OPEN markets for one series (throttled, 429-aware)."""
    out: list[CryptoMarket] = []
    cursor: str | None = None
    pages = 0
    while pages < max_pages:
        params: dict[str, object] = {"series_ticker": series, "status": "open", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(BASE_URL, params=params)
        if resp.status_code == 429:
            time.sleep(2.0)
            continue
        if resp.status_code != 200:
            break
        data = resp.json()
        markets = data.get("markets", [])
        out.extend(_parse_market(m, series, now_s) for m in markets)
        cursor = data.get("cursor")
        pages += 1
        if not cursor or not markets:
            break
        time.sleep(0.3)
    return out


def _is_quoted(m: CryptoMarket, max_spread: float) -> bool:
    """Tradeable iff it has a real two-sided quote with a sane spread."""
    return m.yes_bid > 0.0 and m.yes_ask < 1.0 and (m.yes_ask - m.yes_bid) <= max_spread


def _report(
    markets: list[CryptoMarket], *, max_spread: float, min_oi: float, horizons: set[str],
) -> None:
    by_horizon: dict[str, list[CryptoMarket]] = defaultdict(list)
    for m in markets:
        by_horizon[m.horizon].append(m)

    print(f"\nDiscovered {len(markets)} open crypto markets across "
          f"{len({m.series for m in markets})} series.\n")
    print(f"{'horizon':11} {'total':>6} {'quoted':>7} {'series':>7}  example")
    for h in HORIZON_ORDER:
        ms = by_horizon.get(h, [])
        if not ms:
            continue
        quoted = [m for m in ms if _is_quoted(m, max_spread)]
        n_series = len({m.series for m in ms})
        ex = max(ms, key=lambda m: m.open_interest)
        print(f"{h:11} {len(ms):>6} {len(quoted):>7} {n_series:>7}  "
              f"{ex.series} {ex.sub_title[:30]!r} ask={ex.yes_ask:.2f}")

    print(f"\nTradeable (two-sided quote, spread<={max_spread:.2f}, OI>={min_oi:.0f}, "
          f"horizons={sorted(horizons)}):")
    tradeable = [
        m for m in markets
        if m.horizon in horizons and _is_quoted(m, max_spread) and m.open_interest >= min_oi
    ]
    tradeable.sort(key=lambda m: (-m.open_interest, m.days_to_close))
    if not tradeable:
        print("  (none — loosen --max-spread or --min-open-interest)")
        return
    for m in tradeable[:25]:
        sign = ">=" if m.strike_type == "greater" else "<="
        strike = f"{sign}${m.strike_usd:,.0f}" if m.strike_usd is not None else "?"
        print(f"  {m.series:10} {m.horizon:10} {m.days_to_close:6.1f}d  "
              f"{strike:>14}  bid/ask {m.yes_bid:.2f}/{m.yes_ask:.2f}  "
              f"OI {m.open_interest:,.0f}")
    if len(tradeable) > 25:
        print(f"  ... and {len(tradeable) - 25} more")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Discover Kalshi crypto threshold markets.")
    p.add_argument("--series", default=",".join(DEFAULT_SERIES),
                   help="Comma-separated series roots to scan.")
    p.add_argument("--max-spread", type=float, default=0.10,
                   help="Max yes ask-bid spread for the tradeable list (default 0.10).")
    p.add_argument("--min-open-interest", type=float, default=0.0,
                   help="Min open interest for the tradeable list (default 0).")
    p.add_argument("--horizons", default="daily,weekly,monthly,quarterly+",
                   help="Comma-separated horizons to include as tradeable.")
    p.add_argument("--max-pages", type=int, default=2,
                   help="Max 1000-market pages per series (default 2).")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    series_list = [s.strip() for s in args.series.split(",") if s.strip()]
    horizons = {h.strip() for h in args.horizons.split(",") if h.strip()}
    now_s = datetime.now(UTC).timestamp()

    all_markets: list[CryptoMarket] = []
    with httpx.Client(
        timeout=20.0, headers={"User-Agent": "phantom-copy/discovery"},
    ) as client:
        for i, series in enumerate(series_list):
            if i:
                time.sleep(0.4)
            found = fetch_series(client, series, now_s, args.max_pages)
            if found:
                print(f"  {series}: {len(found)} open", file=sys.stderr)
            all_markets.extend(found)

    if not all_markets:
        print("No open crypto markets found (rate-limited or series changed).",
              file=sys.stderr)
        return 1
    _report(all_markets, max_spread=args.max_spread,
            min_oi=args.min_open_interest, horizons=horizons)
    return 0


if __name__ == "__main__":
    sys.exit(main())
