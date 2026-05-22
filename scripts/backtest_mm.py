"""Market-making backtester for liquid Kalshi 1H / daily range markets.

Validate-first gate for MM (before any live quoting engine). Simulates a
two-sided maker over each market's REAL trade path:

  - Quote bid = mid - half_spread, ask = mid + half_spread, where mid = the last
    trade price (re-quoted after every trade -> quotes lag the market).
  - A resting quote FILLS when a subsequent trade crosses it: trade <= bid -> our
    bid fills at bid (we buy YES); trade >= ask -> our ask fills at ask (we sell
    YES). One contract per crossing trade, capped by +/- max-inventory.
  - This automatically captures ADVERSE SELECTION (our lagging bid keeps filling
    as price falls into it -> we accumulate the losing side), spread capture, and
    the 25%-of-taker MAKER fee on every fill.
  - Leftover inventory settles against Kalshi's REAL result.

PnL is in dollars per contract (prices are in [0,1]). Front-of-queue + zero
latency => OPTIMISTIC upper bound: if MM loses here, it loses worse live.

Run:
    uv run python scripts/backtest_mm.py --half-spreads 0.01,0.02,0.03
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import duckdb


def _maker_fee(price: float) -> float:
    """Kalshi maker fee = 25% of taker (7*p*(1-p) cents), as a probability fraction."""
    p = min(max(price, 0.01), 0.99)
    return 0.25 * max(0.01, 7.0 * p * (1.0 - p)) / 100.0


@dataclass(slots=True)
class Sim:
    close_ms: int
    asset: str
    fills: int
    fees: float
    end_pos: int
    pnl: float


def simulate_market(
    trades: list[tuple[int, float]], result_yes: bool, half_spread: float, max_inv: int,
) -> tuple[int, float, int, float] | None:
    """Return (fills, fees, end_position, pnl) for one market, or None if too thin."""
    if len(trades) < 2:
        return None
    cash = 0.0
    pos = 0
    fills = 0
    fees = 0.0
    mid = trades[0][1]
    for _ts, price in trades[1:]:
        bid = mid - half_spread
        ask = mid + half_spread
        if price <= bid and bid > 0.0 and pos < max_inv:
            fee = _maker_fee(bid)
            cash -= bid + fee
            pos += 1
            fills += 1
            fees += fee
        elif price >= ask and ask < 1.0 and pos > -max_inv:
            fee = _maker_fee(ask)
            cash += ask - fee
            pos -= 1
            fills += 1
            fees += fee
        mid = price
    pnl = cash + pos * (1.0 if result_yes else 0.0)
    return fills, fees, pos, pnl


def _report(half_spread: float, sims: list[Sim]) -> None:
    traded = [s for s in sims if s.fills > 0]
    if not traded:
        print(f"half_spread={half_spread:.2f}: no fills")
        return
    n = len(traded)
    total_pnl = sum(s.pnl for s in traded)
    total_fills = sum(s.fills for s in traded)
    total_fees = sum(s.fees for s in traded)
    prof = sum(1 for s in traded if s.pnl > 0)
    mean_inv = sum(abs(s.end_pos) for s in traded) / n
    traded.sort(key=lambda s: s.close_ms)
    mid = n // 2
    pnl_first = sum(s.pnl for s in traded[:mid])
    pnl_oos = sum(s.pnl for s in traded[mid:])
    print(f"half_spread={half_spread:.2f}  ({half_spread * 200:.0f}c wide quote):")
    print(f"  markets_traded={n}  fills={total_fills}  "
          f"total PnL=${total_pnl:+.2f}  PnL/fill=${total_pnl / max(total_fills, 1):+.4f}")
    print(f"  profitable markets={prof / n:.0%}  maker fees=${total_fees:.2f}  "
          f"mean|end inventory|={mean_inv:.1f}")
    print(f"  in-sample PnL=${pnl_first:+.2f}   OOS PnL=${pnl_oos:+.2f}\n")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MM backtester for Kalshi range markets.")
    p.add_argument("--db", type=Path, default=Path("data/kxcrypto_short.duckdb"))
    p.add_argument("--half-spreads", default="0.01,0.02,0.03",
                   help="Comma list of half-spreads in dollars to test.")
    p.add_argument("--max-inventory", type=int, default=10)
    p.add_argument("--freqs", default="1H,D", help="Market frequencies to include.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.db.is_file():
        print(f"ERROR: db not found at {args.db}", file=sys.stderr)
        return 2
    freqs = tuple(f.strip() for f in args.freqs.split(",") if f.strip())
    in_clause = ",".join(f"'{f}'" for f in freqs)
    con = duckdb.connect(str(args.db), read_only=True)
    markets = con.execute(
        f"SELECT ticker, asset, close_ms, result FROM markets "
        f"WHERE freq IN ({in_clause}) AND result IN ('yes','no')"
    ).fetchall()
    trades_by: dict[str, list[tuple[int, float]]] = {}
    for tk, ts, px in con.execute(
        f"SELECT t.ticker, t.ts_ms, t.yes_price FROM trades t "
        f"JOIN markets m ON t.ticker = m.ticker "
        f"WHERE m.freq IN ({in_clause}) ORDER BY t.ticker, t.ts_ms"
    ).fetchall():
        trades_by.setdefault(tk, []).append((int(ts), float(px)))
    con.close()

    print(f"MM backtest: {len(markets)} markets (freq {freqs}), "
          f"max_inv={args.max_inventory}. Front-of-queue + no latency = OPTIMISTIC.\n")
    for hs in (float(x) for x in args.half_spreads.split(",")):
        sims: list[Sim] = []
        for ticker, asset, close_ms, result in markets:
            out = simulate_market(
                trades_by.get(ticker, []), result == "yes", hs, args.max_inventory,
            )
            if out is not None:
                fills, fees, end_pos, pnl = out
                sims.append(Sim(int(close_ms), asset, fills, fees, end_pos, pnl))
        _report(hs, sims)
    return 0


if __name__ == "__main__":
    sys.exit(main())
