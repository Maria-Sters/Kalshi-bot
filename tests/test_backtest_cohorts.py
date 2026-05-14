"""Day 9 — cohort splitter tests.

Verifies:
  - Splitters drop trades in the correct UTC bucket (hour, weekday, session).
  - Aggregate stats per cohort (n, win rate, mean, total, stddev, sharpe).
  - Empty cohorts return zeros and are still emitted in the canonical order.
  - Midnight / session-boundary trades land on the correct side.
  - `negative_cohorts` honors the min_trades floor and the mean<0 predicate.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Literal

from phantom.backtest import (
    Cohort,
    CohortStats,
    TradeRecord,
    negative_cohorts,
    split_by,
    split_by_hour_of_day,
    split_by_session,
    split_by_weekday_weekend,
)

# -------------------- helpers --------------------

def _at(
    year: int, month: int, day: int,
    hour: int = 0, minute: int = 0, second: int = 0,
) -> float:
    """UTC epoch seconds for a given Y/M/D/H/M/S."""
    return datetime(
        year, month, day, hour, minute, second, tzinfo=UTC,
    ).timestamp()


def _trade(
    entered_at: float,
    *,
    pnl: float = 1.0,
    outcome: Literal["win_at_close", "loss_at_close", "exited_early"] = "win_at_close",
) -> TradeRecord:
    return TradeRecord(
        market_ticker="KXBTC-TEST",
        side="yes",
        entry_price_cents=50,
        exit_price_cents=100 if outcome == "win_at_close" else 0,
        count=1,
        fees_cents=0.5,
        pnl_cents=pnl,
        outcome=outcome,
        entered_at=entered_at,
        closed_at=entered_at + 3600,
    )


# Calendar reference for tests below (UTC):
#   2026-01-05 (Mon)  2026-01-06 (Tue)  2026-01-07 (Wed)  2026-01-08 (Thu)
#   2026-01-09 (Fri)  2026-01-10 (Sat)  2026-01-11 (Sun)  2026-01-12 (Mon)


# -------------------- hour-of-day --------------------

def test_split_by_hour_of_day_always_emits_24_cohorts() -> None:
    cohorts = split_by_hour_of_day(())
    assert len(cohorts) == 24
    assert [c.name for c in cohorts] == [f"{h:02d}:00 UTC" for h in range(24)]
    assert all(c.stats.n_trades == 0 for c in cohorts)


def test_split_by_hour_of_day_buckets_correctly() -> None:
    trades = (
        _trade(_at(2026, 1, 5, 0, 30)),    # hour 0
        _trade(_at(2026, 1, 5, 0, 45)),    # hour 0
        _trade(_at(2026, 1, 5, 14, 0)),    # hour 14
        _trade(_at(2026, 1, 5, 23, 59)),   # hour 23
    )
    cohorts = split_by_hour_of_day(trades)
    by_name = {c.name: c for c in cohorts}
    assert by_name["00:00 UTC"].stats.n_trades == 2
    assert by_name["14:00 UTC"].stats.n_trades == 1
    assert by_name["23:00 UTC"].stats.n_trades == 1
    # Every other hour is empty.
    occupied = {"00:00 UTC", "14:00 UTC", "23:00 UTC"}
    for c in cohorts:
        if c.name not in occupied:
            assert c.stats.n_trades == 0


def test_hour_boundary_at_midnight_crosses_correctly() -> None:
    """23:59:59 UTC stays in hour 23; 00:00:00 the next day is hour 0."""
    trades = (
        _trade(_at(2026, 1, 5, 23, 59, 59)),
        _trade(_at(2026, 1, 6, 0, 0, 0)),
    )
    cohorts = split_by_hour_of_day(trades)
    by_name = {c.name: c for c in cohorts}
    assert by_name["23:00 UTC"].stats.n_trades == 1
    assert by_name["00:00 UTC"].stats.n_trades == 1


# -------------------- weekday / weekend --------------------

def test_split_by_weekday_weekend_canonical_order() -> None:
    cohorts = split_by_weekday_weekend(())
    assert [c.name for c in cohorts] == ["weekday", "weekend"]


def test_weekday_weekend_buckets_correctly() -> None:
    trades = (
        _trade(_at(2026, 1, 5, 12)),    # Mon → weekday
        _trade(_at(2026, 1, 9, 12)),    # Fri → weekday
        _trade(_at(2026, 1, 10, 12)),   # Sat → weekend
        _trade(_at(2026, 1, 11, 12)),   # Sun → weekend
    )
    weekday, weekend = split_by_weekday_weekend(trades)
    assert weekday.name == "weekday"
    assert weekday.stats.n_trades == 2
    assert weekend.name == "weekend"
    assert weekend.stats.n_trades == 2


def test_weekend_boundary_friday_to_saturday() -> None:
    """Fri 23:59 UTC is still weekday; Sat 00:00 UTC is weekend."""
    fri_late = _trade(_at(2026, 1, 9, 23, 59))    # Friday
    sat_start = _trade(_at(2026, 1, 10, 0, 0))    # Saturday
    weekday, weekend = split_by_weekday_weekend((fri_late, sat_start))
    assert weekday.stats.n_trades == 1
    assert weekend.stats.n_trades == 1


def test_weekend_boundary_sunday_to_monday() -> None:
    """Sun 23:59 UTC is weekend; Mon 00:00 UTC is weekday."""
    sun_late = _trade(_at(2026, 1, 11, 23, 59))   # Sunday
    mon_start = _trade(_at(2026, 1, 12, 0, 0))    # Monday
    weekday, weekend = split_by_weekday_weekend((sun_late, mon_start))
    assert weekday.stats.n_trades == 1
    assert weekend.stats.n_trades == 1


# -------------------- session --------------------

def test_split_by_session_canonical_order() -> None:
    cohorts = split_by_session(())
    assert [c.name for c in cohorts] == ["Asia", "Europe", "US"]


def test_session_buckets_by_utc_hour() -> None:
    trades = (
        _trade(_at(2026, 1, 5, 3)),     # 03:00 → Asia
        _trade(_at(2026, 1, 5, 7, 59)), # 07:59 → Asia (just inside)
        _trade(_at(2026, 1, 5, 8, 0)),  # 08:00 → Europe (boundary)
        _trade(_at(2026, 1, 5, 12)),    # 12:00 → Europe
        _trade(_at(2026, 1, 5, 13, 59)),# 13:59 → Europe (just inside)
        _trade(_at(2026, 1, 5, 14, 0)), # 14:00 → US (boundary)
        _trade(_at(2026, 1, 5, 20)),    # 20:00 → US
    )
    asia, europe, us = split_by_session(trades)
    assert asia.stats.n_trades == 2
    assert europe.stats.n_trades == 3
    assert us.stats.n_trades == 2


# -------------------- aggregate stats --------------------

def test_cohort_stats_computes_aggregates() -> None:
    """Hand-rolled trade set with known mean / win rate / total."""
    trades = (
        _trade(_at(2026, 1, 5, 12), pnl=3.0, outcome="win_at_close"),
        _trade(_at(2026, 1, 5, 12), pnl=-2.0, outcome="loss_at_close"),
        _trade(_at(2026, 1, 5, 12), pnl=5.0, outcome="win_at_close"),
        _trade(_at(2026, 1, 5, 12), pnl=1.0, outcome="exited_early"),
    )
    cohorts = split_by_hour_of_day(trades)
    noon = next(c for c in cohorts if c.name == "12:00 UTC")
    assert noon.stats.n_trades == 4
    assert noon.stats.total_pnl_cents == 7.0
    assert math.isclose(noon.stats.mean_pnl_per_trade, 7.0 / 4)
    # Win rate counts win_at_close only — 2 of 4.
    assert math.isclose(noon.stats.win_rate, 0.5)
    assert noon.stats.pnl_stddev > 0.0
    assert noon.stats.sharpe != 0.0


def test_cohort_with_one_trade_has_zero_stddev_and_zero_sharpe() -> None:
    """Single-trade cohort: stddev undefined, sharpe defined as 0."""
    trades = (_trade(_at(2026, 1, 5, 9), pnl=2.0),)
    cohorts = split_by_hour_of_day(trades)
    nine = next(c for c in cohorts if c.name == "09:00 UTC")
    assert nine.stats.n_trades == 1
    assert nine.stats.pnl_stddev == 0.0
    assert nine.stats.sharpe == 0.0


def test_empty_cohort_returns_zero_stats() -> None:
    """Cohorts that get no trades have CohortStats() of all zeros."""
    cohorts = split_by_session(())
    for c in cohorts:
        assert c.stats == CohortStats(0, 0.0, 0.0, 0.0, 0.0, 0.0)


# -------------------- split_by generic primitive --------------------

def test_split_by_with_explicit_names_emits_empty_buckets() -> None:
    trades = (_trade(_at(2026, 1, 5, 12)),)
    cohorts = split_by(
        trades, key=lambda _t: "a", cohort_names=("a", "b", "c"),
    )
    assert [c.name for c in cohorts] == ["a", "b", "c"]
    assert cohorts[0].stats.n_trades == 1
    assert cohorts[1].stats.n_trades == 0
    assert cohorts[2].stats.n_trades == 0


def test_split_by_without_names_sorts_alphabetically_and_drops_empty() -> None:
    trades = (
        _trade(_at(2026, 1, 5, 1)),
        _trade(_at(2026, 1, 5, 2)),
    )
    boundary = _at(2026, 1, 5, 2)
    cohorts = split_by(
        trades, key=lambda t: "zebra" if t.entered_at < boundary else "apple",
    )
    # Alphabetical + only buckets with trades.
    assert [c.name for c in cohorts] == ["apple", "zebra"]
    assert all(c.stats.n_trades == 1 for c in cohorts)


def test_cohort_trades_tuple_preserves_input_order() -> None:
    """Trades within a cohort appear in the order they were given."""
    t1 = _trade(_at(2026, 1, 5, 12), pnl=1.0)
    t2 = _trade(_at(2026, 1, 5, 12), pnl=2.0)
    t3 = _trade(_at(2026, 1, 5, 12), pnl=3.0)
    cohorts = split_by_hour_of_day((t1, t2, t3))
    noon = next(c for c in cohorts if c.name == "12:00 UTC")
    assert noon.trades == (t1, t2, t3)


# -------------------- negative_cohorts --------------------

def test_negative_cohorts_picks_losers_only() -> None:
    losing = Cohort(
        name="bad",
        trades=(_trade(_at(2026, 1, 5, 12), pnl=-3.0),) * 5,
        stats=CohortStats(5, 0.0, -15.0, -3.0, 0.0, 0.0),
    )
    winning = Cohort(
        name="good",
        trades=(_trade(_at(2026, 1, 5, 12), pnl=2.0),) * 5,
        stats=CohortStats(5, 1.0, 10.0, 2.0, 0.0, 0.0),
    )
    bad = negative_cohorts((losing, winning), min_trades=1)
    assert bad == (losing,)


def test_negative_cohorts_respects_min_trades_floor() -> None:
    """A single unlucky trade isn't a regime — exclude with min_trades."""
    tiny_loser = Cohort(
        name="tiny",
        trades=(_trade(_at(2026, 1, 5, 12), pnl=-10.0),),
        stats=CohortStats(1, 0.0, -10.0, -10.0, 0.0, 0.0),
    )
    big_loser = Cohort(
        name="big",
        trades=(_trade(_at(2026, 1, 5, 12), pnl=-1.0),) * 50,
        stats=CohortStats(50, 0.0, -50.0, -1.0, 0.0, 0.0),
    )
    assert negative_cohorts((tiny_loser, big_loser), min_trades=10) == (big_loser,)


def test_negative_cohorts_ignores_zero_mean_cohorts() -> None:
    """Cohort with mean exactly 0 is not negative."""
    flat = Cohort(
        name="flat",
        trades=(_trade(_at(2026, 1, 5, 12), pnl=0.0),) * 5,
        stats=CohortStats(5, 0.5, 0.0, 0.0, 1.0, 0.0),
    )
    assert negative_cohorts((flat,)) == ()


def test_negative_cohorts_skips_empty_cohorts() -> None:
    """Empty cohort: stats.mean == 0 → not negative (handled by float comparison)."""
    empty = Cohort(name="empty", trades=(), stats=CohortStats(0, 0.0, 0.0, 0.0, 0.0, 0.0))
    assert negative_cohorts((empty,), min_trades=1) == ()


# -------------------- integration: real synthetic trades --------------------

def test_cohorts_work_on_real_backtest_output() -> None:
    """End-to-end: generate windows, run backtest, slice trades by cohort."""
    from phantom.backtest import (
        SweepConfig,
        SyntheticConfig,
        generate_synthetic_windows,
        run_backtest,
    )
    ds = generate_synthetic_windows(
        100, SyntheticConfig(seed=42, threshold_drift_pct=0.03),
    )
    cfg = SweepConfig(min_external_margin_pct=0.001, confidence_slope=25.0)
    result = run_backtest(ds.windows, strategy_factory=cfg.make_strategy)
    # Pre-condition for the test: the strategy must produce SOME trades.
    assert result.trade_count > 0

    by_hour = split_by_hour_of_day(result.trades)
    by_session = split_by_session(result.trades)
    by_dow = split_by_weekday_weekend(result.trades)

    # Trade counts conserve across the partition.
    assert sum(c.stats.n_trades for c in by_hour) == result.trade_count
    assert sum(c.stats.n_trades for c in by_session) == result.trade_count
    assert sum(c.stats.n_trades for c in by_dow) == result.trade_count

    # Total PnL conserves across the partition too.
    summed_pnl = sum(c.stats.total_pnl_cents for c in by_hour)
    assert math.isclose(summed_pnl, result.total_pnl_cents)
