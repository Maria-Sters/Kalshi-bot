"""Type 1 parameter sweep — synthetic (Sprint 2 Day 8) or hybrid (Sprint 3 Day 8).

Generates BacktestWindows, runs a parameter grid through chronological
time-series CV (60/20/20), ranks by validation mean PnL per trade (with
a min-trade floor), and re-tests the winner on held-out data. Optionally
gates on a worst-cohort PnL floor (Sprint 3 Day 4). Exits 0 iff the
winner passes the OOS-degradation guard AND the cohort gate (if set).

Two data sources:
  - Synthetic (default): geometric-random-walk BTC + synth Kalshi book.
    Fast, deterministic by --seed, reproduces Sprint 2 results.
  - Hybrid (--hybrid): real Binance 1m klines from `data/binance.duckdb`
    + synth Kalshi book. Real BTC microstructure; real UTC timestamps
    so cohort labels are meaningful.

This is the playbook's "99 of 100 ideas die here" gate.

Usage:
    # Sprint 2 synthetic sweep (default)
    uv run python scripts/sweep_type1.py --n 500 --seed 42 --grid wide

    # Sprint 3 hybrid sweep — real BTC over a 6-month range
    uv run python scripts/sweep_type1.py --hybrid \
        --start 2025-11-15 --end 2026-05-14 --grid wide \
        --worst-cohort-floor -5
"""
from __future__ import annotations

import argparse
import itertools
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.backtest import (
    HybridConfig,
    SweepConfig,
    SyntheticConfig,
    generate_hybrid_windows,
    generate_synthetic_windows,
    rank_by,
    run_full_pipeline,
)


def _build_grid(name: str) -> list[SweepConfig]:
    """Pick a grid by name. Small grids are fast; wide grids are thorough."""
    if name == "tiny":
        return [
            SweepConfig(min_external_margin_pct=0.005, max_entry_price_cents=85),
            SweepConfig(min_external_margin_pct=0.01, max_entry_price_cents=85),
            SweepConfig(min_external_margin_pct=0.005, max_entry_price_cents=70),
        ]
    if name == "default":
        margins = [0.001, 0.005, 0.01]
        spreads = [5, 10]
        max_entries = [70, 80, 85]
        targets = [90, 100]
        slopes = [5.0, 10.0]
        return [
            SweepConfig(
                min_external_margin_pct=m,
                max_spread_cents=s,
                max_entry_price_cents=e,
                target_exit_cents=t,
                confidence_slope=sl,
            )
            for m, s, e, t, sl in itertools.product(
                margins, spreads, max_entries, targets, slopes,
            )
        ]
    if name == "wide":
        margins = [0.001, 0.005, 0.01, 0.02]
        spreads = [2, 5, 10, 15]
        max_entries = [60, 70, 80, 85, 90]
        targets = [70, 80, 90, 100]
        slopes = [5.0, 10.0, 15.0, 20.0]
        return [
            SweepConfig(
                min_external_margin_pct=m,
                max_spread_cents=s,
                max_entry_price_cents=e,
                target_exit_cents=t,
                confidence_slope=sl,
            )
            for m, s, e, t, sl in itertools.product(
                margins, spreads, max_entries, targets, slopes,
            )
        ]
    raise SystemExit(f"unknown grid: {name!r} (try tiny|default|wide)")


def _print_top(results: tuple, n: int = 5) -> None:
    if not results:
        print("  (no results)")
        return
    print(f"  {'mean_pnl':>9}  {'trades':>6}  {'win%':>5}  {'sharpe':>7}  config")
    for r in results[:n]:
        cfg = r.config
        print(
            f"  {r.mean_pnl_per_trade:>9.2f}  {r.n_trades:>6}  "
            f"{r.win_rate * 100:>4.1f}%  {r.sharpe:>7.2f}  "
            f"margin={cfg.min_external_margin_pct:.3f} "
            f"spread<={cfg.max_spread_cents} "
            f"entry<={cfg.max_entry_price_cents} "
            f"target={cfg.target_exit_cents} "
            f"slope={cfg.confidence_slope}"
        )


def _hybrid_windows(args: argparse.Namespace) -> tuple:
    """Build hybrid windows from the Binance cache. Returns the windows tuple."""
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"ERROR: Binance cache not found at {db_path}. "
              f"Run scripts/backfill_binance.py first.", file=sys.stderr)
        raise SystemExit(2)
    start_ms = int(datetime.fromisoformat(args.start)
                   .replace(tzinfo=UTC).timestamp() * 1000)
    end_ms = int(datetime.fromisoformat(args.end)
                 .replace(tzinfo=UTC).timestamp() * 1000)
    if start_ms >= end_ms:
        print(f"ERROR: --start ({args.start}) must precede --end ({args.end})",
              file=sys.stderr)
        raise SystemExit(2)
    # Read-only so we don't conflict with any concurrent backfill writer.
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        ds = generate_hybrid_windows(
            conn, start_ms, end_ms,
            config=HybridConfig(
                seed=args.seed,
                ticks_per_window=args.ticks_per_window,
            ),
        )
    finally:
        conn.close()
    return ds.windows


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    # Data source selection
    p.add_argument("--hybrid", action="store_true",
                   help="Use real BTC from Binance cache + synth Kalshi book "
                        "instead of synthetic GRW BTC")
    # Synthetic-mode args
    p.add_argument("--n", type=int, default=300,
                   help="synthetic windows (default 300; ignored in --hybrid)")
    p.add_argument("--seed", type=int, default=0,
                   help="RNG seed (default 0; threshold-randomness seed in both modes)")
    p.add_argument("--vol", type=float, default=0.02,
                   help="per-window BTC vol (synthetic only; default 0.02)")
    p.add_argument("--drift", type=float, default=0.0,
                   help="per-window BTC drift (synthetic only; default 0.0)")
    # Hybrid-mode args
    p.add_argument("--start", default=None,
                   help="ISO start date for --hybrid (UTC)")
    p.add_argument("--end", default=None,
                   help="ISO end date for --hybrid (UTC)")
    p.add_argument("--db", default="data/binance.duckdb",
                   help="Binance cache path for --hybrid (default data/binance.duckdb)")
    p.add_argument("--ticks-per-window", type=int, default=10,
                   help="Ticks per hybrid window (default 10)")
    # Sweep args
    p.add_argument("--grid", default="default", help="tiny|default|wide")
    p.add_argument("--min-trades", type=int, default=10,
                   help="filter configs with <N trades on val")
    p.add_argument("--max-degradation", type=float, default=0.20,
                   help="OOS-degradation pass threshold (default 0.20)")
    p.add_argument("--worst-cohort-floor", type=float, default=None,
                   help="Reject configs whose worst UTC-hour cohort mean PnL "
                        "is below this floor (in cents). Off by default; "
                        "set to a negative number like -5 to enforce a "
                        "regime-stability gate alongside OOS.")
    p.add_argument("--min-cohort-trades", type=int, default=3,
                   help="Floor for what counts as an eligible cohort "
                        "when --worst-cohort-floor is set (default 3)")
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args(argv)

    if args.hybrid:
        if args.start is None or args.end is None:
            print("ERROR: --hybrid requires --start and --end", file=sys.stderr)
            return 2
        print(f"Loading hybrid windows from {args.db} "
              f"({args.start} -> {args.end}, seed={args.seed})...")
        windows = _hybrid_windows(args)
        n_windows = len(windows)
        print(f"  Hybrid windows generated: {n_windows}")
        if n_windows == 0:
            print("ERROR: no windows produced. Check the cache covers this range.",
                  file=sys.stderr)
            return 1
    else:
        print(f"Generating {args.n} synthetic windows "
              f"(seed={args.seed}, vol={args.vol})...")
        dataset = generate_synthetic_windows(
            args.n,
            SyntheticConfig(
                seed=args.seed,
                vol_per_window_pct=args.vol,
                drift_per_window_pct=args.drift,
            ),
        )
        windows = dataset.windows
        n_windows = len(windows)

    grid = _build_grid(args.grid)
    print(f"Sweeping {len(grid)} configs over {n_windows} windows...")
    report = run_full_pipeline(
        grid, windows,
        min_trades=args.min_trades,
        max_degradation_pct=args.max_degradation,
        worst_cohort_floor=args.worst_cohort_floor,
        min_cohort_trades=args.min_cohort_trades,
    )

    print(f"\nSplit: train={len(report.split.train)}  "
          f"val={len(report.split.val)}  test={len(report.split.test)}")

    print("\nTop 5 configs on TRAIN:")
    _print_top(rank_by(report.train_results, min_trades=args.min_trades))
    print("\nTop 5 configs on VAL:")
    _print_top(rank_by(report.val_results, min_trades=args.min_trades))

    if report.best_config is None:
        print("\nNo config passed the min-trades floor on validation. "
              "Strategy is too restrictive OR data is too sparse.")
        return 1

    print(f"\nBest config (by val): {report.best_config}")
    print("\nTEST set re-run:")
    t = report.test_result
    print(f"  trades={t.n_trades}  win%={t.win_rate*100:.1f}%  "
          f"mean_pnl={t.mean_pnl_per_trade:.2f}c  "
          f"sharpe={t.sharpe:.2f}")

    print(f"\nOOS check ({report.oos.metric_name}):")
    print(f"  val_metric  = {report.oos.val_metric:.3f}")
    print(f"  test_metric = {report.oos.test_metric:.3f}")
    print(f"  degradation = {report.oos.degradation_pct:+.1%}")
    print(f"  limit       = {report.oos.max_degradation_pct:.1%}")
    print(f"  {'PASS' if report.oos.passed else 'FAIL'}: {report.oos.reason}")

    cohort_passed = True
    if report.cohort_report is not None:
        cr = report.cohort_report
        print("\nWorst-cohort gate (UTC hour-of-day):")
        print(f"  floor        = {cr.floor:+.2f}c")
        print(f"  min trades   = {cr.min_cohort_trades}")
        if cr.worst_cohort is not None:
            wc = cr.worst_cohort
            print(f"  worst cohort = {wc.name} "
                  f"({wc.stats.n_trades} trades, "
                  f"win {wc.stats.win_rate * 100:.1f}%, "
                  f"mean {wc.stats.mean_pnl_per_trade:+.2f}c)")
        print(f"  {'PASS' if cr.passed else 'FAIL'}: {cr.reason}")
        cohort_passed = cr.passed

    if args.verbose:
        print("\nAll val results sorted:")
        _print_top(
            rank_by(report.val_results, min_trades=args.min_trades),
            n=len(report.val_results),
        )

    return 0 if (report.oos.passed and cohort_passed) else 1


if __name__ == "__main__":
    raise SystemExit(main())
