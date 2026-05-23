"""Avellaneda-Stoikov market-making simulator vs naive quoting, on REAL Kalshi trade paths.

The validate-first gate for Track A (liquidity provision) BEFORE any Chicago-VPS / colo
spend. backtest_mm.py showed naive symmetric two-sided quoting LOSES to adverse selection
(~ -1.7c to -2.9c per fill): a lagging quote keeps filling the side the market is moving
INTO. The Avellaneda-Stoikov (2008) framework is the standard fix -- it skews quotes by
inventory and widens the spread with volatility/time:

  reservation price : r = mid - q * gamma * sigma^2 * tau     (q = inventory, tau = time-to-close)
  optimal spread    : delta = gamma * sigma^2 * tau + (2/gamma) * ln(1 + gamma/k)
  bid = r - delta/2 , ask = r + delta/2

Inventory skew is the key mechanic: as you accumulate YES (q>0), r drops -> your bid drops
(stop buying into a falling market) and your ask drops (unload) -- directly fighting the
adverse selection that sank the naive maker.

DATA HONESTY: Kalshi's public API gives NO historical L2 depth, so fills are simulated off
the real TRADE path (trade <= bid -> we buy YES at bid; trade >= ask -> we sell YES at ask),
front-of-queue + zero latency = OPTIMISTIC upper bound. Crypto 1H/D is the HARDEST (most
efficient) testbed; if A-S can't beat naive here it won't elsewhere. 25%-of-taker maker fee
on every fill; leftover inventory settles vs Kalshi's REAL result.

Verdict: does A-S inventory-skewed quoting turn the naive negative PnL/fill positive? If not,
Track A is not worth the infrastructure -- keep the discretionary cockpit.

Run:
    uv run python scripts/backtest_mm_avellaneda.py --gammas 1,2,5,10,20 --k 50
"""
from __future__ import annotations

import argparse
import math
import statistics
import sys
from pathlib import Path

import duckdb


def _maker_fee(price: float) -> float:
    p = min(max(price, 0.01), 0.99)
    return 0.25 * max(0.01, 7.0 * p * (1.0 - p)) / 100.0


def _sigma(prices: list[float]) -> float:
    diffs = [prices[i + 1] - prices[i] for i in range(len(prices) - 1)]
    return statistics.pstdev(diffs) if len(diffs) >= 2 else 0.02


def sim_naive(trades: list[tuple[int, float]], result_yes: bool, half: float,
              max_inv: int) -> tuple[int, float, int, float] | None:
    """backtest_mm.py's symmetric quoting: bid/ask = lagging mid +/- half_spread."""
    if len(trades) < 2:
        return None
    pos = fills = 0
    cash = fees = 0.0
    mid = trades[0][1]
    for _ts, p in trades[1:]:
        bid, ask = mid - half, mid + half
        if p <= bid and bid > 0.0 and pos < max_inv:
            fee = _maker_fee(bid)
            cash -= bid + fee
            pos += 1
            fills += 1
            fees += fee
        elif p >= ask and ask < 1.0 and pos > -max_inv:
            fee = _maker_fee(ask)
            cash += ask - fee
            pos -= 1
            fills += 1
            fees += fee
        mid = p
    return fills, fees, pos, cash + pos * (1.0 if result_yes else 0.0)


def sim_avellaneda(trades: list[tuple[int, float]], result_yes: bool, close_ms: int,
                   gamma: float, k: float, max_inv: int) -> tuple[int, float, int, float] | None:
    """Inventory-skewed, volatility/time-aware quoting (Avellaneda-Stoikov)."""
    if len(trades) < 2:
        return None
    prices = [p for _ts, p in trades]
    sig2 = _sigma(prices) ** 2
    t0 = trades[0][0]
    t_end = close_ms if close_ms and close_ms > t0 else trades[-1][0]
    horizon = max(1, t_end - t0)
    base = (2.0 / gamma) * math.log1p(gamma / k)  # spread floor as tau -> 0
    cash = 0.0
    pos = fills = 0
    fees = 0.0
    mid = prices[0]
    for ts, p in trades[1:]:
        tau = max(0.0, min(1.0, (t_end - ts) / horizon))
        r = mid - pos * gamma * sig2 * tau               # reservation price (inventory skew)
        half = min(0.49, max(0.005, 0.5 * (gamma * sig2 * tau + base)))
        bid, ask = r - half, r + half
        if p <= bid and bid > 0.0 and pos < max_inv:
            fee = _maker_fee(bid)
            cash -= bid + fee
            pos += 1
            fills += 1
            fees += fee
        elif p >= ask and ask < 1.0 and pos > -max_inv:
            fee = _maker_fee(ask)
            cash += ask - fee
            pos -= 1
            fills += 1
            fees += fee
        mid = p
    return fills, fees, pos, cash + pos * (1.0 if result_yes else 0.0)


def _agg(results: list[tuple[int, float, int, float]]) -> tuple[int, int, float, float, float]:
    traded = [r for r in results if r and r[0] > 0]
    if not traded:
        return 0, 0, 0.0, 0.0, 0.0
    n = len(traded)
    fills = sum(r[0] for r in traded)
    pnl = sum(r[3] for r in traded)
    prof = sum(1 for r in traded if r[3] > 0) / n
    mean_inv = sum(abs(r[2]) for r in traded) / n
    return n, fills, pnl, prof, mean_inv


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Avellaneda-Stoikov vs naive MM on Kalshi trades.")
    p.add_argument("--db", type=Path, default=Path("data/kxcrypto_short.duckdb"))
    p.add_argument("--freqs", default="1H,D")
    p.add_argument("--naive-half", type=float, default=0.02)
    p.add_argument("--gammas", default="1,2,5,10,20", help="Risk-aversion sweep.")
    p.add_argument("--k", type=float, default=50.0, help="Order-flow intensity (sets base spread).")
    p.add_argument("--max-inventory", type=int, default=10)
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
        f"SELECT ticker, close_ms, result FROM markets "
        f"WHERE freq IN ({in_clause}) AND result IN ('yes','no')"
    ).fetchall()
    trades_by: dict[str, list[tuple[int, float]]] = {}
    for tk, ts, px in con.execute(
        f"SELECT t.ticker, t.ts_ms, t.yes_price FROM trades t JOIN markets m "
        f"ON t.ticker = m.ticker WHERE m.freq IN ({in_clause}) ORDER BY t.ticker, t.ts_ms"
    ).fetchall():
        trades_by.setdefault(tk, []).append((int(ts), float(px)))
    con.close()

    gammas = [float(g) for g in args.gammas.split(",")]
    print(f"A-S MM sim: {len(markets)} markets (freq {freqs}), max_inv={args.max_inventory}, "
          f"k={args.k}. Front-of-queue + no latency = OPTIMISTIC.\n")

    naive = [sim_naive(trades_by.get(tk, []), res == "yes", args.naive_half, args.max_inventory)
             for tk, _cm, res in markets]
    n, fills, pnl, prof, inv = _agg(naive)
    print(f"  {'strategy':22s} {'mkts':>5s} {'fills':>6s} {'PnL/fill':>9s} "
          f"{'totPnL':>9s} {'prof%':>6s} {'|inv|':>6s}")
    print(f"  {'naive half=' + format(args.naive_half, '.2f'):22s} {n:5d} {fills:6d} "
          f"{pnl / max(fills, 1) * 100:+8.2f}c {pnl:+8.2f}$ {prof:5.0%} {inv:6.1f}")
    for g in gammas:
        res = [sim_avellaneda(trades_by.get(tk, []), r == "yes", int(cm), g, args.k,
                              args.max_inventory) for tk, cm, r in markets]
        n, fills, pnl, prof, inv = _agg(res)
        print(f"  {'A-S gamma=' + format(g, '.1f'):22s} {n:5d} {fills:6d} "
              f"{pnl / max(fills, 1) * 100:+8.2f}c {pnl:+8.2f}$ {prof:5.0%} {inv:6.1f}")
    print("\nVerdict: does any A-S row turn PnL/fill positive (or clearly beat naive)? "
          "If not, adverse selection wins -- skip the colo spend, keep the cockpit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
