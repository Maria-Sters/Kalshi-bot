"""Cohort splitter — slice trades by time-of-day to surface regime sensitivity.

The playbook is explicit: "performance varies dramatically by time of
day." A strategy with +3c mean PnL overall may be +8c in US hours and
-2c in Asian hours. Cohort analysis exposes that, and the negative
cohorts become candidates for a skip filter (Sprint 3+).

Day 9 operates on the trade tape, not on `SweepResult`: SweepResult is
already aggregated and has lost per-trade timestamps. Each splitter
takes `tuple[TradeRecord, ...]` (entry-time tagged) and returns
`tuple[Cohort, ...]` with per-cohort PnL stats in the same shape as
SweepResult sans the (config, n_windows) preface.

Cohort buckets use the trade's `entered_at` (epoch seconds, UTC).
"""
from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from phantom.backtest.harness import TradeRecord


@dataclass(frozen=True, slots=True)
class CohortStats:
    """Aggregate PnL stats for one cohort of trades.

    Empty cohorts return zeros for everything — they sort to the bottom
    of any ranking and are explicitly distinguishable via `n_trades == 0`.
    """
    n_trades: int
    win_rate: float
    total_pnl_cents: float
    mean_pnl_per_trade: float
    pnl_stddev: float
    sharpe: float


@dataclass(frozen=True, slots=True)
class Cohort:
    """Named subset of trades with aggregate stats."""
    name: str
    trades: tuple[TradeRecord, ...]
    stats: CohortStats


def _stats(trades: Sequence[TradeRecord]) -> CohortStats:
    if not trades:
        return CohortStats(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    pnls = [t.pnl_cents for t in trades]
    wins = sum(1 for t in trades if t.outcome == "win_at_close")
    mean = sum(pnls) / len(pnls)
    stddev = statistics.pstdev(pnls) if len(pnls) > 1 else 0.0
    sharpe = (mean / stddev * math.sqrt(len(pnls))) if stddev > 0 else 0.0
    return CohortStats(
        n_trades=len(trades),
        win_rate=wins / len(trades),
        total_pnl_cents=sum(pnls),
        mean_pnl_per_trade=mean,
        pnl_stddev=stddev,
        sharpe=sharpe,
    )


def split_by(
    trades: Sequence[TradeRecord],
    *,
    key: Callable[[TradeRecord], str],
    cohort_names: Sequence[str] | None = None,
) -> tuple[Cohort, ...]:
    """Partition trades by `key(trade) -> bucket_name`.

    If `cohort_names` is provided, the returned tuple follows that order
    and includes empty cohorts for names with no trades. Otherwise the
    returned cohorts are sorted alphabetically by name and only cohorts
    with at least one trade appear.
    """
    buckets: dict[str, list[TradeRecord]] = {}
    for t in trades:
        buckets.setdefault(key(t), []).append(t)
    if cohort_names is not None:
        names: list[str] = list(cohort_names)
    else:
        names = sorted(buckets.keys())
    return tuple(
        Cohort(
            name=name,
            trades=tuple(buckets.get(name, ())),
            stats=_stats(buckets.get(name, ())),
        )
        for name in names
    )


# -------------------- predicates and named splitters --------------------

_HOUR_NAMES: tuple[str, ...] = tuple(f"{h:02d}:00 UTC" for h in range(24))
_WEEKDAY_NAMES: tuple[str, ...] = ("weekday", "weekend")
_SESSION_NAMES: tuple[str, ...] = ("Asia", "Europe", "US")


def _hour_of_day(t: TradeRecord) -> str:
    return _HOUR_NAMES[datetime.fromtimestamp(t.entered_at, tz=UTC).hour]


def _weekday_weekend(t: TradeRecord) -> str:
    # Monday=0..Sunday=6
    dow = datetime.fromtimestamp(t.entered_at, tz=UTC).weekday()
    return "weekend" if dow >= 5 else "weekday"


def _session(t: TradeRecord) -> str:
    h = datetime.fromtimestamp(t.entered_at, tz=UTC).hour
    # Non-overlapping coverage of 24 hours.
    # Asia    : 00:00-07:59 UTC (Tokyo open, HK/Sydney bracket)
    # Europe  : 08:00-13:59 UTC (London open up to NY open at 14:30)
    # US      : 14:00-23:59 UTC (NY open through evening)
    if h < 8:
        return "Asia"
    if h < 14:
        return "Europe"
    return "US"


def split_by_hour_of_day(trades: Sequence[TradeRecord]) -> tuple[Cohort, ...]:
    """Bucket trades by UTC hour-of-day of entry. Always emits 24 cohorts."""
    return split_by(trades, key=_hour_of_day, cohort_names=_HOUR_NAMES)


def split_by_weekday_weekend(trades: Sequence[TradeRecord]) -> tuple[Cohort, ...]:
    """Bucket trades into 2 cohorts: weekday (Mon-Fri UTC) and weekend (Sat-Sun UTC)."""
    return split_by(trades, key=_weekday_weekend, cohort_names=_WEEKDAY_NAMES)


def split_by_session(trades: Sequence[TradeRecord]) -> tuple[Cohort, ...]:
    """Bucket trades into 3 sessions by UTC hour: Asia (00-08), Europe (08-14), US (14-24)."""
    return split_by(trades, key=_session, cohort_names=_SESSION_NAMES)


def negative_cohorts(
    cohorts: Sequence[Cohort],
    *,
    min_trades: int = 1,
) -> tuple[Cohort, ...]:
    """Cohorts with mean PnL < 0 AND at least `min_trades` trades.

    The point of the floor is to ignore a single unlucky trade — a
    cohort with 1 loss isn't a regime, it's noise. Sprint 3 uses these
    as candidates for a time-of-day skip filter; only act on cohorts
    where the sample size justifies the conclusion.
    """
    return tuple(
        c for c in cohorts
        if c.stats.n_trades >= min_trades and c.stats.mean_pnl_per_trade < 0
    )
