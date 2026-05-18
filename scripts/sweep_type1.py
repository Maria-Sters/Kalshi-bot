"""Type 1 parameter sweep — synthetic, hybrid, or real-Kalshi.

Generates BacktestWindows, runs a parameter grid through chronological
time-series CV (60/20/20), ranks by validation mean PnL per trade (with
a min-trade floor), and re-tests the winner on held-out data. Optionally
gates on a worst-cohort PnL floor (Sprint 3 Day 4). Exits 0 iff the
winner passes the OOS-degradation guard AND the cohort gate (if set).

Three data sources:
  - Synthetic (default): geometric-random-walk BTC + synth Kalshi book.
    Fast, deterministic by --seed, reproduces Sprint 2 results.
  - Hybrid (--hybrid): real Binance 1m klines from `data/binance.duckdb`
    + synth Kalshi book. Real BTC microstructure; real UTC timestamps
    so cohort labels are meaningful. Sprint 3 Day 8.
  - Real Kalshi (--kalshi-db PATH): real Kalshi trades from a backfill
    DuckDB (KXBTC or KXBTC15M) + real Binance BTC. Sprint 4 Day 8 pivot
    — Sprint 4 acceptance #2 satisfaction path. Requires both
    `data/binance.duckdb` (BTC ground truth) and the Kalshi DB.

This is the playbook's "99 of 100 ideas die here" gate.

Usage:
    # Sprint 2 synthetic sweep (default)
    uv run python scripts/sweep_type1.py --n 500 --seed 42 --grid wide

    # Sprint 3 hybrid sweep — real BTC over a 6-month range
    uv run python scripts/sweep_type1.py --hybrid \
        --start 2025-11-15 --end 2026-05-14 --grid wide \
        --worst-cohort-floor -5

    # Sprint 4 real-Kalshi sweep — KXBTC15M dataset
    uv run python scripts/sweep_type1.py \
        --kalshi-db data/kxbtc15m.duckdb \
        --start 2026-05-02 --end 2026-05-16 --grid wide \
        --worst-cohort-floor -5
"""
from __future__ import annotations

import argparse
import dataclasses
import itertools
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.backtest import (
    HybridConfig,
    RealKalshiConfig,
    SweepConfig,
    SyntheticConfig,
    generate_hybrid_windows,
    generate_real_kalshi_windows,
    generate_synthetic_windows,
    rank_by,
    run_full_pipeline,
)


def _parse_forbidden_hours(raw: str | None) -> frozenset[int]:
    """Parse `--forbidden-utc-hours` value into a validated set of 0..23 ints."""
    if not raw:
        return frozenset()
    out: set[int] = set()
    for piece in raw.split(","):
        token = piece.strip()
        if not token:
            continue
        try:
            h = int(token)
        except ValueError as exc:
            raise SystemExit(
                f"ERROR: --forbidden-utc-hours: '{token}' is not an integer"
            ) from exc
        if not 0 <= h <= 23:
            raise SystemExit(
                f"ERROR: --forbidden-utc-hours: {h} is not in 0..23"
            )
        out.add(h)
    return frozenset(out)


def _build_grid(
    name: str, *, margins_override: list[float] | None = None,
) -> list[SweepConfig]:
    """Pick a grid by name. Small grids are fast; wide grids are thorough.

    `margins_override` (Sprint 5): when provided, replaces the named grid's
    margins dimension with these values. Other dimensions are unchanged.
    Useful for tuning per-universe (15-min KXBTC15M markets want smaller
    margins than 1-hour KXBTC).
    """
    if name == "tiny":
        if margins_override:
            return [
                SweepConfig(min_external_margin_pct=m, max_entry_price_cents=85)
                for m in margins_override
            ]
        return [
            SweepConfig(min_external_margin_pct=0.005, max_entry_price_cents=85),
            SweepConfig(min_external_margin_pct=0.01, max_entry_price_cents=85),
            SweepConfig(min_external_margin_pct=0.005, max_entry_price_cents=70),
        ]
    if name == "default":
        margins = margins_override if margins_override else [0.001, 0.005, 0.01]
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
        margins = margins_override if margins_override else [0.001, 0.005, 0.01, 0.02]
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


def _real_kalshi_windows(args: argparse.Namespace) -> tuple:
    """Build real-Kalshi windows from the KXBTC backfill + external cache(s).

    Reads all DBs read-only so the script can run alongside an in-flight
    backfill writer without conflicting on the DuckDB exclusive lock.
    The series (KXBTC 1h vs KXBTC15M) is auto-detected from the markets
    table per the loader's `_window_seconds_for_series` logic.

    External source resolution (Sprint 5 Step B):
      - Binance is always included (path: --db, default data/binance.duckdb).
      - Coinbase is added when --coinbase-db is set (path optional, defaults
        to data/coinbase.duckdb when the flag is passed without a value).
        With both sources, per-window external is the mean of the two and
        `disagreement_bps` records cross-source spread.
    """
    from phantom.backtest.loaders.consensus_external import ExternalKlineSource

    kalshi_path = Path(args.kalshi_db)
    binance_path = Path(args.db)
    if not kalshi_path.is_file():
        print(f"ERROR: Kalshi DB not found at {kalshi_path}. "
              f"Run scripts/backfill_kxbtc.py first.", file=sys.stderr)
        raise SystemExit(2)
    if not binance_path.is_file():
        print(f"ERROR: Binance cache not found at {binance_path}. "
              f"Run scripts/backfill_binance.py first.", file=sys.stderr)
        raise SystemExit(2)
    coinbase_path: Path | None = None
    if args.coinbase_db is not None:
        coinbase_path = Path(args.coinbase_db)
        if not coinbase_path.is_file():
            print(f"ERROR: Coinbase cache not found at {coinbase_path}. "
                  f"Run scripts/backfill_coinbase.py first.", file=sys.stderr)
            raise SystemExit(2)
    start_ms = int(datetime.fromisoformat(args.start)
                   .replace(tzinfo=UTC).timestamp() * 1000)
    end_ms = int(datetime.fromisoformat(args.end)
                 .replace(tzinfo=UTC).timestamp() * 1000)
    if start_ms >= end_ms:
        print(f"ERROR: --start ({args.start}) must precede --end ({args.end})",
              file=sys.stderr)
        raise SystemExit(2)
    kalshi_conn = duckdb.connect(str(kalshi_path), read_only=True)
    binance_conn = duckdb.connect(str(binance_path), read_only=True)
    coinbase_conn = (
        duckdb.connect(str(coinbase_path), read_only=True)
        if coinbase_path is not None else None
    )
    try:
        external_sources = [
            ExternalKlineSource(
                conn=binance_conn, symbol="BTCUSDT", name="binance",
            ),
        ]
        if coinbase_conn is not None:
            external_sources.append(
                ExternalKlineSource(
                    conn=coinbase_conn, symbol="BTC-USD", name="coinbase",
                )
            )
            print("  external sources: binance + coinbase "
                  "(consensus mean, disagreement_bps recorded per window)")
        else:
            print("  external sources: binance only "
                  "(pass --coinbase-db to enable consensus external)")
        ds = generate_real_kalshi_windows(
            kalshi_conn, binance_conn, start_ms, end_ms,
            config=RealKalshiConfig(
                min_trades_per_window=args.min_trades_per_window,
            ),
            external_sources=external_sources,
        )
    finally:
        kalshi_conn.close()
        binance_conn.close()
        if coinbase_conn is not None:
            coinbase_conn.close()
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
    # Real-Kalshi-mode args
    p.add_argument("--kalshi-db", default=None,
                   help="Path to Kalshi backfill DuckDB (e.g. data/kxbtc15m.duckdb). "
                        "When set, sweep runs against real Kalshi trades + real Binance "
                        "instead of synthetic or hybrid windows. Requires --start/--end. "
                        "Implies the loader auto-detects series (1h KXBTC vs 15min KXBTC15M).")
    p.add_argument("--min-trades-per-window", type=int, default=3,
                   help="Minimum Kalshi trades per window for inclusion in the "
                        "real-Kalshi loader (default 3; only used with --kalshi-db)")
    p.add_argument("--coinbase-db", default=None,
                   help="Path to Coinbase cache DuckDB (e.g. data/coinbase.duckdb). "
                        "When set alongside --kalshi-db, the external BTC reference "
                        "is the mean of Binance + Coinbase prices at window open/close. "
                        "Kalshi settles on CF Benchmarks BRTI (Coinbase IS a constituent, "
                        "Binance is NOT) — a Binance-only external is structurally "
                        "biased away from settlement. Sprint 5 Step B. Each window's "
                        "external_at_open.disagreement_bps records cross-source spread "
                        "so strategies can choose to skip wide-divergence windows.")
    # Strategy selection (Sprint 5)
    p.add_argument("--strategy", default="type1", choices=["type1", "type2"],
                   help="Which strategy class to evaluate (default: type1 — "
                        "WindowOpen directional entry; type2 — mid-window "
                        "directional entry with regime gate, Sprint 5 follow-"
                        "up to the Type-1-broken-on-full-window-data finding).")
    p.add_argument("--entry-after-seconds", type=int, default=300,
                   help="Type 2 only: seconds into the window before the entry "
                        "decision fires (default 300 = minute 5 of a 15-min "
                        "KXBTC15M window). Applied uniformly across the grid.")
    p.add_argument("--regime-min-yes-mid", type=int, default=30,
                   help="Type 2 only: lower bound of the wide-regime yes_mid "
                        "band at entry tick (default 30c). yes_mid below this "
                        "-> tight regime, skip.")
    p.add_argument("--regime-max-yes-mid", type=int, default=70,
                   help="Type 2 only: upper bound of the wide-regime yes_mid "
                        "band at entry tick (default 70c). yes_mid above this "
                        "-> tight regime, skip.")
    # Sweep args
    p.add_argument("--grid", default="default", help="tiny|default|wide")
    p.add_argument("--margins", default=None,
                   help="Comma-separated list of min_external_margin_pct values "
                        "to override the grid's margin dimension (e.g. "
                        "--margins 0.0001,0.001,0.005). When set, the grid is "
                        "regenerated with these margins; all other dimensions "
                        "unchanged. Useful for tuning per-universe (15-min "
                        "markets want smaller margins than 1-hour).")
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
    p.add_argument("--forbidden-utc-hours", default=None,
                   help="Comma-separated UTC hours (0..23) the strategy must "
                        "skip at window-open. Used to apply a regime guard "
                        "learned from a prior cohort-gate run on train data. "
                        "Example: --forbidden-utc-hours 14,21 (Sprint 4 Day 8 "
                        "Step 6). Applied uniformly across the entire grid.")
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args(argv)

    if args.kalshi_db is not None and args.hybrid:
        print("ERROR: --kalshi-db and --hybrid are mutually exclusive "
              "(both are real-data modes — pick one).", file=sys.stderr)
        return 2

    if args.kalshi_db is not None:
        if args.start is None or args.end is None:
            print("ERROR: --kalshi-db requires --start and --end", file=sys.stderr)
            return 2
        print(f"Loading real-Kalshi windows from {args.kalshi_db} + {args.db} "
              f"({args.start} -> {args.end})...")
        windows = _real_kalshi_windows(args)
        n_windows = len(windows)
        print(f"  Real-Kalshi windows generated: {n_windows}")
        if n_windows == 0:
            print("ERROR: no windows produced. Check the Kalshi DB has trades "
                  "in this range AND the Binance cache covers the window edges.",
                  file=sys.stderr)
            return 1
    elif args.hybrid:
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

    margins_override: list[float] | None = None
    if args.margins:
        try:
            margins_override = [float(s.strip()) for s in args.margins.split(",") if s.strip()]
        except ValueError:
            print(f"ERROR: --margins parse failed: {args.margins!r}", file=sys.stderr)
            return 2
        if not margins_override or any(m < 0 for m in margins_override):
            print(f"ERROR: --margins must be non-negative floats: {args.margins!r}",
                  file=sys.stderr)
            return 2
        print(f"Margin override: {margins_override}")
    grid = _build_grid(args.grid, margins_override=margins_override)
    forbidden_hours = _parse_forbidden_hours(args.forbidden_utc_hours)
    if forbidden_hours:
        grid = [
            dataclasses.replace(cfg, forbidden_utc_hours=forbidden_hours)
            for cfg in grid
        ]
        hours_str = ",".join(f"{h:02d}" for h in sorted(forbidden_hours))
        print(f"Regime guard: skipping entries at UTC hour(s) {{{hours_str}}}")
    if args.strategy == "type2":
        grid = [
            dataclasses.replace(
                cfg,
                strategy_kind="type2",
                entry_after_seconds=args.entry_after_seconds,
                regime_min_yes_mid=args.regime_min_yes_mid,
                regime_max_yes_mid=args.regime_max_yes_mid,
            )
            for cfg in grid
        ]
        print(
            f"Strategy: Type 2 (mid-window) — entry_after={args.entry_after_seconds}s "
            f"regime_band=[{args.regime_min_yes_mid},{args.regime_max_yes_mid}]"
        )
    else:
        print("Strategy: Type 1 (window-open)")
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
