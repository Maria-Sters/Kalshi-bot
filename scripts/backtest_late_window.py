"""Backtest the LATE-WINDOW pocket on 15M crypto markets vs REAL settlement.

Validate-first gate (step 1) for the late-window thesis. The 15M efficiency
calibration EXCLUDED the last 60s; a look there showed larger gaps (~+/-0.11)
than the 60-840s baseline (~+/-0.06) -- a possible expiry-convergence mispricing.
This tests it PROPERLY:

  - ONE market-level decision per market (the latest trade in the late window),
    NOT per-trade -- per-trade counts are correlated within a market and inflate
    significance.
  - Settled against Kalshi's REAL `result` (no proxy).
  - After Kalshi fees. Entry at the observed trade price (taker fill; spread is
    NOT modeled -> OPTIMISTIC upper bound).
  - In/out-of-sample split by time (rule is the same; OOS = the honest read).

Model-free on purpose: tests whether late-window PRICE bands are mispriced vs
settlement, isolating the pocket without the (skeptical) log-normal model or any
futures signal. Conservative 2%/trade sizing is simulated for an equity curve,
but the verdict is mean PnL/$ > 0 after fees, STABLE out-of-sample.

Run:
    uv run python scripts/backtest_late_window.py --entry-window 60 --size 0.02
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import duckdb


def _fee(price: float) -> float:
    p = min(max(price, 0.01), 0.99)
    return max(0.01, 7.0 * p * (1.0 - p)) / 100.0


# Pre-specified late-window rules (not data-mined): yes-price -> action or None.
def _favorite(p: float) -> str | None:
    if p > 0.55:
        return "BUY_YES"
    if p < 0.45:
        return "BUY_NO"
    return None


def _buy_mid_yes(p: float) -> str | None:
    return "BUY_YES" if 0.30 <= p < 0.55 else None


def _fade_lowmid(p: float) -> str | None:
    return "BUY_NO" if 0.10 <= p < 0.30 else None


RULES = {
    "favorite (p>.55 yes / p<.45 no)": _favorite,
    "buy_mid_yes [.30,.55)": _buy_mid_yes,
    "fade_lowmid [.10,.30) -> NO": _fade_lowmid,
}


@dataclass(slots=True)
class Decision:
    close_ms: int
    pnl_per_dollar: float


def _pnl_per_dollar(action: str, yes_price: float, result_yes: bool) -> float:
    if action == "BUY_YES":
        entry, won = yes_price, result_yes
    else:
        entry, won = 1.0 - yes_price, not result_yes
    payoff = (1.0 if won else 0.0) - entry - _fee(entry)
    return payoff / max(entry, 0.01)


def _summarize(name: str, decisions: list[Decision], size: float) -> None:
    if not decisions:
        print(f"\n[{name}] 0 trades")
        return
    decisions.sort(key=lambda d: d.close_ms)
    n = len(decisions)
    wins = sum(1 for d in decisions if d.pnl_per_dollar > 0)
    mean = sum(d.pnl_per_dollar for d in decisions) / n
    mid = n // 2
    first = decisions[:mid]
    oos = decisions[mid:]
    mean_first = sum(d.pnl_per_dollar for d in first) / len(first) if first else 0.0
    mean_oos = sum(d.pnl_per_dollar for d in oos) / len(oos) if oos else 0.0
    bankroll = 1.0
    for d in decisions:
        bankroll *= 1.0 + size * d.pnl_per_dollar
    print(f"\n[{name}]  n={n}  win={wins / n:.1%}  mean PnL/$={mean:+.4f}")
    print(f"    in-sample={mean_first:+.4f}   OOS={mean_oos:+.4f}   "
          f"equity x{bankroll:.3f} (@{size:.0%}/trade)")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backtest the 15M late-window pocket.")
    p.add_argument("--db", type=Path, default=Path("data/kxcrypto_short.duckdb"))
    p.add_argument("--entry-window", type=int, default=60,
                   help="Decision uses the latest trade within this many seconds of close.")
    p.add_argument("--entry-floor", type=int, default=5,
                   help="...but no closer than this many seconds (avoid final-second chaos).")
    p.add_argument("--size", type=float, default=0.02, help="Bankroll fraction per trade.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.db.is_file():
        print(f"ERROR: db not found at {args.db}", file=sys.stderr)
        return 2
    floor_ms, win_ms = args.entry_floor * 1000, args.entry_window * 1000
    con = duckdb.connect(str(args.db), read_only=True)
    rows = con.execute(
        f"""
        WITH lw AS (
            SELECT t.ticker, t.yes_price, m.close_ms, m.result,
                   row_number() OVER (PARTITION BY t.ticker ORDER BY t.ts_ms DESC) AS rn
            FROM trades t JOIN markets m ON t.ticker = m.ticker
            WHERE m.freq = '15M' AND m.result IN ('yes', 'no')
              AND (m.close_ms - t.ts_ms) BETWEEN {floor_ms} AND {win_ms}
              AND t.yes_price > 0 AND t.yes_price < 1
        )
        SELECT ticker, close_ms, yes_price, result FROM lw WHERE rn = 1
        """
    ).fetchall()
    con.close()

    print(f"Late-window universe: {len(rows)} 15M markets with a trade "
          f"{args.entry_floor}-{args.entry_window}s before close.")
    print("Entry at trade price (no spread = optimistic). Verdict = mean PnL/$ > 0, stable OOS.")
    for name, rule in RULES.items():
        decisions: list[Decision] = []
        for _ticker, close_ms, price, result in rows:
            action = rule(float(price))
            if action is None:
                continue
            ppd = _pnl_per_dollar(action, float(price), result == "yes")
            decisions.append(Decision(int(close_ms), ppd))
        _summarize(name, decisions, args.size)
    return 0


if __name__ == "__main__":
    sys.exit(main())
