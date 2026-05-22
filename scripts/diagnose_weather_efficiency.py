"""Calibration gate for Kalshi daily high-temp markets (Kalshi-only, no external data).

Step 2 of the validate-first WEATHER plan -- the CHEAP gate before any forecast work.
Answers two questions using only Kalshi's own prices + REAL settlement:

  1. CALIBRATION: at the market's most-informed moment (last trade >= LEAD minutes
     before close), does the traded yes-price equal the realized YES frequency? A
     well-calibrated, efficient market prices itself correctly and leaves nothing on
     the table after fees.
  2. NAIVE EDGE: would dumb price-only rules (buy the favorite; buy strong favorites;
     fade longshots), held to REAL settlement, make money after Kalshi fees? Tested at
     the MARKET level (one decision per market -- per-trade counts are correlated and
     inflate significance) with an out-of-sample time split.

If the near-close price is well-calibrated and naive rules lose after fees, any real
edge must come from a SKILLFUL FORECAST beating the price EARLIER -- which is exactly
what step 3 (backtest_weather_forecast.py) tests. If favorites are already underpriced
here, we have a pocket without any model. Either way this is the honest read.

Run:
    uv run python scripts/diagnose_weather_efficiency.py --lead-min 30
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import duckdb


def _fee(price: float) -> float:
    p = min(max(price, 0.01), 0.99)
    return max(0.01, 7.0 * p * (1.0 - p)) / 100.0


def _pnl_per_dollar(action: str, yes_price: float, result_yes: bool) -> float:
    if action == "BUY_YES":
        entry, won = yes_price, result_yes
    else:
        entry, won = 1.0 - yes_price, not result_yes
    payoff = (1.0 if won else 0.0) - entry - _fee(entry)
    return payoff / max(entry, 0.01)


@dataclass(slots=True)
class Decision:
    close_ms: int
    yes_price: float
    result_yes: bool


def _decision_price(trades: list[tuple[int, float]], cutoff_ms: int) -> float | None:
    """Last trade price at or before ``cutoff_ms`` (trades sorted ascending by ts)."""
    best: float | None = None
    for ts, px in trades:
        if ts <= cutoff_ms:
            best = px
        else:
            break
    return best


def _summarize_rule(name: str, decs: list[Decision], action_of) -> None:
    picked = [(d, action_of(d.yes_price)) for d in decs]
    picked = [(d, a) for d, a in picked if a is not None]
    if not picked:
        print(f"  [{name:24s}] 0 trades")
        return
    picked.sort(key=lambda da: da[0].close_ms)
    ppds = [_pnl_per_dollar(a, d.yes_price, d.result_yes) for d, a in picked]
    n = len(ppds)
    wins = sum(1 for x in ppds if x > 0)
    mean = sum(ppds) / n
    mid = n // 2
    first = ppds[:mid]
    oos = ppds[mid:]
    mf = sum(first) / len(first) if first else 0.0
    mo = sum(oos) / len(oos) if oos else 0.0
    print(f"  [{name:24s}] n={n:5d}  win={wins / n:5.1%}  "
          f"PnL/$={mean:+.4f}  in={mf:+.4f}  OOS={mo:+.4f}")


def _favorite(p: float) -> str | None:
    if p >= 0.55:
        return "BUY_YES"
    if p <= 0.45:
        return "BUY_NO"
    return None


def _strong_fav(p: float) -> str | None:
    if 0.80 <= p <= 0.97:
        return "BUY_YES"
    if 0.03 <= p <= 0.20:
        return "BUY_NO"
    return None


def _fade_longshot(p: float) -> str | None:
    # Buy the cheap side outright (longshot bias = cheap side too cheap?).
    if 0.03 <= p <= 0.20:
        return "BUY_YES"
    if 0.80 <= p <= 0.97:
        return "BUY_NO"
    return None


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Calibration gate for Kalshi daily high-temp.")
    p.add_argument("--db", type=Path, default=Path("data/kxweather.duckdb"))
    p.add_argument("--lead-min", type=int, default=30,
                   help="Decision uses the last trade >= this many minutes before close.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.db.is_file():
        print(f"ERROR: db not found at {args.db}", file=sys.stderr)
        return 2
    lead_ms = args.lead_min * 60_000
    con = duckdb.connect(str(args.db), read_only=True)
    markets = con.execute(
        "SELECT ticker, city, close_ms, result FROM markets WHERE result IN ('yes','no')"
    ).fetchall()
    trades_by: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for tk, ts, px in con.execute(
        "SELECT ticker, ts_ms, yes_price FROM trades "
        "WHERE yes_price > 0 AND yes_price < 1 ORDER BY ticker, ts_ms"
    ).fetchall():
        trades_by[tk].append((int(ts), float(px)))
    con.close()

    decs: list[Decision] = []
    by_city: dict[str, int] = defaultdict(int)
    for tk, city, close_ms, result in markets:
        px = _decision_price(trades_by.get(tk, []), int(close_ms) - lead_ms)
        if px is None:
            continue
        decs.append(Decision(int(close_ms), float(px), result == "yes"))
        by_city[city] += 1

    n_settled = len(markets)
    n_dec = len(decs)
    if n_dec == 0:
        print(f"{n_settled} settled markets but 0 had a trade >= {args.lead_min}min before "
              f"close. Backfill may still be running, or temp markets are too thin.")
        return 0
    base = sum(1 for d in decs if d.result_yes) / n_dec
    print(f"Weather calibration gate: {n_settled} settled markets, {n_dec} tradeable "
          f"(trade >= {args.lead_min}min pre-close). YES base rate={base:.1%}.")
    print(f"  tradeable by city: " + ", ".join(f"{c}={n}" for c, n in sorted(by_city.items())))

    # Calibration table: does price predict realized YES frequency?
    print("\nCALIBRATION  (price decile -> realized YES rate; gap>0 = favorites cheap):")
    print("  decile        n   mean_price   yes_rate     gap")
    buckets: dict[int, list[Decision]] = defaultdict(list)
    for d in decs:
        buckets[min(9, int(d.yes_price * 10))].append(d)
    for b in range(10):
        bd = buckets.get(b, [])
        if not bd:
            continue
        mp = sum(d.yes_price for d in bd) / len(bd)
        yr = sum(1 for d in bd if d.result_yes) / len(bd)
        print(f"  [{b / 10:.1f},{(b + 1) / 10:.1f})  {len(bd):5d}   "
              f"{mp:8.3f}   {yr:8.3f}  {yr - mp:+7.3f}")

    # Naive price-only rules, held to REAL settlement, after fees, market-level + OOS.
    print("\nNAIVE RULES  (held to settlement, after fees, market-level, time-split OOS):")
    _summarize_rule("favorite >=.55 / <=.45", decs, _favorite)
    _summarize_rule("strong fav [.80,.97]", decs, _strong_fav)
    _summarize_rule("fade longshot [.03,.20]", decs, _fade_longshot)
    print("\nVerdict = is any rule's PnL/$ > 0 AND stable OOS? If not, the near-close price "
          "is efficient and the only hope is a forecast beating it earlier (step 3).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
