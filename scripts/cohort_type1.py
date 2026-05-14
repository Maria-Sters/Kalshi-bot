"""Day 9 — slice the Type 1 strategy's trade tape by time-of-day cohorts.

The playbook warns that "performance varies dramatically by time of
day." A strategy that is overall profitable can still bleed PnL in a
narrow window — and the obvious answer is a time-of-day skip filter.
This CLI surfaces those cohorts: hour-of-day (UTC), session
(Asia / Europe / US), and weekday / weekend.

Default behavior reproduces the Day 8 sweep dataset (seed=42, n=500,
default SyntheticConfig) and runs the Day 8 winning configuration
(margin=0.005, spread<=2, entry<=60, target=100, slope=20.0) against
it. Pass --rerun-sweep to re-derive the winner from a fresh sweep
instead of using the hard-coded Day 8 result.

Usage:
    uv run python scripts/cohort_type1.py
    uv run python scripts/cohort_type1.py --n 1000 --seed 7
    uv run python scripts/cohort_type1.py --rerun-sweep --grid wide
"""
from __future__ import annotations

import argparse
import itertools
from collections.abc import Sequence

from phantom.backtest import (
    Cohort,
    SweepConfig,
    SyntheticConfig,
    generate_synthetic_windows,
    negative_cohorts,
    run_backtest,
    run_full_pipeline,
    split_by_hour_of_day,
    split_by_session,
    split_by_weekday_weekend,
)

# Day 8 winning configuration, locked in by the sweep on
# `--n 500 --seed 42 --grid wide`. Override with --rerun-sweep to
# re-derive after data-generation changes.
DAY8_WINNER = SweepConfig(
    min_external_margin_pct=0.005,
    max_spread_cents=2,
    max_entry_price_cents=60,
    target_exit_cents=100,
    confidence_slope=20.0,
)


def _wide_grid() -> list[SweepConfig]:
    """Same grid as sweep_type1.py's `wide` preset (1280 configs)."""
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


_HEADER = (
    f"  {'cohort':<14}  {'trades':>6}  {'win%':>5}  "
    f"{'mean':>8}  {'total':>10}  {'sharpe':>7}"
)


def _print_cohort_table(title: str, cohorts: Sequence[Cohort]) -> None:
    print(f"\n== {title} ==")
    print(_HEADER)
    for c in cohorts:
        s = c.stats
        if s.n_trades == 0:
            print(f"  {c.name:<14}  {'-':>6}  {'-':>5}  {'-':>8}  {'-':>10}  {'-':>7}")
        else:
            print(
                f"  {c.name:<14}  {s.n_trades:>6}  "
                f"{s.win_rate * 100:>4.1f}%  "
                f"{s.mean_pnl_per_trade:>+7.2f}c  "
                f"{s.total_pnl_cents:>+9.2f}c  "
                f"{s.sharpe:>+7.2f}"
            )


def _flag_negatives(cohorts: Sequence[Cohort], min_trades: int) -> None:
    bad = negative_cohorts(cohorts, min_trades=min_trades)
    if not bad:
        print(f"  (no cohort with >={min_trades} trades has negative mean PnL)")
        return
    names = [
        f"{c.name} ({c.stats.n_trades} trades, "
        f"mean {c.stats.mean_pnl_per_trade:+.2f}c)"
        for c in bad
    ]
    print(f"  candidate skip-filter cohorts: {', '.join(names)}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--n", type=int, default=500, help="synthetic windows (default 500)")
    p.add_argument("--seed", type=int, default=42, help="RNG seed (default 42)")
    p.add_argument("--vol", type=float, default=0.02, help="per-window BTC vol")
    p.add_argument("--drift", type=float, default=0.0, help="per-window BTC drift")
    p.add_argument(
        "--rerun-sweep", action="store_true",
        help="Re-derive the winning config via full sweep instead of "
             "using the hard-coded Day 8 winner",
    )
    p.add_argument(
        "--min-cohort-trades", type=int, default=3,
        help="floor for flagging a cohort as a skip-filter candidate (default 3)",
    )
    args = p.parse_args(argv)

    print(f"Generating {args.n} synthetic windows (seed={args.seed}, vol={args.vol})...")
    dataset = generate_synthetic_windows(
        args.n,
        SyntheticConfig(
            seed=args.seed,
            vol_per_window_pct=args.vol,
            drift_per_window_pct=args.drift,
        ),
    )

    if args.rerun_sweep:
        print("Re-running full sweep to pick the winner...")
        report = run_full_pipeline(_wide_grid(), dataset.windows, min_trades=10)
        if report.best_config is None:
            print("No config passed min-trades on validation. Aborting cohort run.")
            return 1
        winner = report.best_config
        print(
            f"Winner from sweep: margin={winner.min_external_margin_pct} "
            f"spread<={winner.max_spread_cents} "
            f"entry<={winner.max_entry_price_cents} "
            f"target={winner.target_exit_cents} "
            f"slope={winner.confidence_slope}"
        )
    else:
        winner = DAY8_WINNER
        print(
            f"Using Day 8 winner: margin={winner.min_external_margin_pct} "
            f"spread<={winner.max_spread_cents} "
            f"entry<={winner.max_entry_price_cents} "
            f"target={winner.target_exit_cents} "
            f"slope={winner.confidence_slope}"
        )

    result = run_backtest(dataset.windows, strategy_factory=winner.make_strategy)
    print(
        f"\nOverall: {result.trade_count} trades  "
        f"win {result.win_rate * 100:.1f}%  "
        f"total {result.total_pnl_cents:+.2f}c  "
        f"fees {result.total_fees_cents:.2f}c"
    )
    if result.trade_count == 0:
        print("No trades produced — cannot analyze cohorts. "
              "Try --rerun-sweep, a different --seed, or a different --vol.")
        return 1

    by_hour = split_by_hour_of_day(result.trades)
    by_session = split_by_session(result.trades)
    by_dow = split_by_weekday_weekend(result.trades)

    _print_cohort_table("Hour of day (UTC)", by_hour)
    _flag_negatives(by_hour, args.min_cohort_trades)

    _print_cohort_table("Session", by_session)
    _flag_negatives(by_session, args.min_cohort_trades)

    _print_cohort_table("Weekday / Weekend", by_dow)
    _flag_negatives(by_dow, args.min_cohort_trades)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
