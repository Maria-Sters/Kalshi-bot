"""Sprint 5 Day 3 diagnostic — bucket all train cohorts on the Type 2
loose-gate winner config to identify the full set of UTC-hour weak spots.

Sprint 5 Step 6 v1 (sweep with --forbidden-utc-hours 18) revealed whack-a-
mole behavior: guarding 18:00 UTC moved the next-worst cohort to 07:00 UTC.
This script answers the diagnostic question: how many distinct UTC hours
are below the -5c floor on the train set? Few (2-3) -> isolated regime
weak spots, the multi-hour guard is the disciplined fix. Many (5+) ->
the strategy is regime-brittle in a way that whack-a-mole would just
overfit.

This is the train-only counterpart to what the cohort gate would do
post-hoc on the full dataset. We use train cohorts to avoid leaking
val/test selection into the guard, fixing one of the Sprint 4 retro
caveats (mild val leakage in the regime guard).

READ-ONLY: no DB writes, no API calls.
"""
from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.backtest.cohorts import split_by_hour_of_day
from phantom.backtest.harness import run_backtest
from phantom.backtest.loaders.kalshi_db import (
    RealKalshiConfig,
    generate_real_kalshi_windows,
)
from phantom.backtest.sweep import SweepConfig, time_series_split


def main() -> int:
    kalshi_db = Path("data/kxbtc15m_v2.duckdb")
    binance_db = Path("data/binance.duckdb")
    if not kalshi_db.is_file() or not binance_db.is_file():
        print("ERROR: required DBs missing", file=sys.stderr)
        return 1

    start = int(datetime(2026, 5, 2, tzinfo=UTC).timestamp() * 1000)
    end = int(datetime(2026, 5, 16, tzinfo=UTC).timestamp() * 1000)

    print("Loading v2 windows...")
    k = duckdb.connect(str(kalshi_db), read_only=True)
    b = duckdb.connect(str(binance_db), read_only=True)
    try:
        ds = generate_real_kalshi_windows(
            k, b, start, end,
            config=RealKalshiConfig(min_trades_per_window=10),
        )
    finally:
        k.close()
        b.close()
    print(f"  windows: {len(ds.windows)}")

    # Chronological 60/20/20 split — match the sweep's internal split.
    split = time_series_split(ds.windows)
    print(f"  train: {len(split.train)}  val: {len(split.val)}  test: {len(split.test)}")

    # Loose-gate Type 2 winner config from earlier sweep:
    #   margin=0.0001 spread<=5 entry<=70 target=90 slope=5.0
    #   regime=[20,80] strategy=type2 (no guard)
    cfg = SweepConfig(
        min_external_margin_pct=0.0001,
        max_spread_cents=5,
        max_entry_price_cents=70,
        target_exit_cents=90,
        confidence_slope=5.0,
        confidence_cap=0.95,
        strategy_kind="type2",
        entry_after_seconds=300,
        regime_min_yes_mid=20,
        regime_max_yes_mid=80,
    )

    print("\nRunning loose-gate Type 2 on TRAIN slice...")
    train_result = run_backtest(
        split.train, strategy_factory=cfg.make_strategy,
    )
    print(f"  trades: {len(train_result.trades)}")
    print(f"  total PnL: {train_result.total_pnl_cents:.2f}c")
    print(f"  mean PnL: "
          f"{train_result.total_pnl_cents/max(len(train_result.trades),1):.2f}c/trade")
    print(f"  win rate: {train_result.win_rate*100:.1f}%")

    cohorts = split_by_hour_of_day(train_result.trades)
    floor = -5.0
    min_trades = 3

    print(f"\nAll UTC-hour cohorts on TRAIN (floor={floor:+.2f}c, "
          f"min_trades={min_trades}):")
    print(f"  {'hour':>10}  {'trades':>6}  {'win%':>5}  {'mean':>8}  {'verdict'}")
    bad_hours: list[int] = []
    for c in cohorts:
        n = c.stats.n_trades
        if n == 0:
            continue
        mean = c.stats.mean_pnl_per_trade
        win = c.stats.win_rate * 100
        if n >= min_trades and mean < floor:
            verdict = "FAIL (below floor)"
            hour = int(c.name.split(":")[0])
            bad_hours.append(hour)
        elif n < min_trades:
            verdict = "below min_trades — ignored by gate"
        else:
            verdict = "OK"
        print(f"  {c.name:>10}  {n:6d}  {win:>4.1f}%  {mean:>+7.2f}c  {verdict}")

    print()
    print(f"Bad hours (TRAIN): {sorted(bad_hours)}")
    if not bad_hours:
        print("  -> No weak hours found; cohort gate would pass cleanly.")
    elif len(bad_hours) <= 3:
        print(f"  -> {len(bad_hours)} weak hour(s) — isolated regime spots, "
              "multi-hour guard is the disciplined fix.")
    else:
        print(f"  -> {len(bad_hours)} weak hours — strategy is regime-brittle. "
              "Whack-a-mole guarding risks overfitting; needs longer backfill "
              "or different regime feature than UTC hour.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
