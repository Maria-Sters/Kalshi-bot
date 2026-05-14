"""Parameter sweep + chronological time-series CV + OOS-degradation guard.

The playbook is explicit: 99 of 100 strategy ideas die at the sweep.
This module is the gate.

Pipeline:
  1. Enumerate a parameter grid (`SweepConfig` per point).
  2. For each config, run the backtest harness over `train` and `val`
     window subsets.
  3. Rank configs by val performance (mean PnL per trade with a min
     trade-count floor to avoid over-fit-to-noise).
  4. Re-run the top config on `test` (held out).
  5. OOS check: degradation from val to test must be <= max_degradation_pct.
     Anything else is overfit; reject.

`run_sweep` is synchronous and sequential. For a real ~500-config run
this takes minutes; parallelism is a Sprint 3 optimization.
"""
from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from phantom.backtest.harness import BacktestResult, BacktestWindow, run_backtest
from phantom.execution.fee_model import DEFAULT_FEE_MODEL, KalshiFeeModel
from phantom.strategy.type1_btc_open import Type1BtcWindowOpen


@dataclass(frozen=True, slots=True)
class SweepConfig:
    """One point in the Type 1 parameter space."""
    min_external_margin_pct: float = 0.005
    max_spread_cents: int = 10
    max_entry_price_cents: int = 85
    target_exit_cents: int = 100
    confidence_slope: float = 10.0
    confidence_cap: float = 0.95

    def make_strategy(self) -> Type1BtcWindowOpen:
        """Mint a Type1BtcWindowOpen with this config's parameters."""
        return Type1BtcWindowOpen(
            min_external_margin_pct=self.min_external_margin_pct,
            max_spread_cents=self.max_spread_cents,
            max_entry_price_cents=self.max_entry_price_cents,
            target_exit_cents=self.target_exit_cents,
            confidence_slope=self.confidence_slope,
            confidence_cap=self.confidence_cap,
        )


@dataclass(frozen=True, slots=True)
class SweepResult:
    """Outcome of running one config against one window-set."""
    config: SweepConfig
    n_windows: int
    n_decisions: int
    n_trades: int
    win_rate: float
    total_pnl_cents: float
    mean_pnl_per_trade: float
    pnl_stddev: float
    sharpe: float

    @property
    def trades_per_window(self) -> float:
        if self.n_windows == 0:
            return 0.0
        return self.n_trades / self.n_windows


@dataclass(frozen=True, slots=True)
class CvSplit:
    """Single chronological train / val / test split."""
    train: tuple[BacktestWindow, ...]
    val: tuple[BacktestWindow, ...]
    test: tuple[BacktestWindow, ...]


@dataclass(frozen=True, slots=True)
class OosCheck:
    """Result of the OOS-degradation guard."""
    passed: bool
    metric_name: str
    val_metric: float
    test_metric: float
    degradation_pct: float
    max_degradation_pct: float
    reason: str


# -------------------- chronological split --------------------

def time_series_split(
    windows: Sequence[BacktestWindow],
    *,
    train_fraction: float = 0.6,
    val_fraction: float = 0.2,
    test_fraction: float = 0.2,
) -> CvSplit:
    """Split windows chronologically into train / val / test.

    Fractions must sum to 1.0. Order is preserved (no shuffling).
    """
    total = train_fraction + val_fraction + test_fraction
    if not math.isclose(total, 1.0, abs_tol=1e-6):
        raise ValueError(
            f"fractions must sum to 1.0, got {total} "
            f"({train_fraction}+{val_fraction}+{test_fraction})"
        )
    if any(f < 0 for f in (train_fraction, val_fraction, test_fraction)):
        raise ValueError("fractions must be non-negative")
    n = len(windows)
    if n == 0:
        return CvSplit(train=(), val=(), test=())

    train_end = round(n * train_fraction)
    val_end = round(n * (train_fraction + val_fraction))
    # Clamp to bounds in case of rounding off-by-one.
    train_end = max(0, min(n, train_end))
    val_end = max(train_end, min(n, val_end))

    train = tuple(windows[:train_end])
    val = tuple(windows[train_end:val_end])
    test = tuple(windows[val_end:])
    return CvSplit(train=train, val=val, test=test)


# -------------------- single-config evaluation --------------------

def _summarize(
    result: BacktestResult,
    config: SweepConfig,
    n_windows: int,
) -> SweepResult:
    pnls = [t.pnl_cents for t in result.trades]
    if not pnls:
        return SweepResult(
            config=config, n_windows=n_windows,
            n_decisions=result.decisions, n_trades=0,
            win_rate=0.0, total_pnl_cents=0.0,
            mean_pnl_per_trade=0.0, pnl_stddev=0.0, sharpe=0.0,
        )
    mean = sum(pnls) / len(pnls)
    stddev = statistics.pstdev(pnls) if len(pnls) > 1 else 0.0
    sharpe = (mean / stddev * math.sqrt(len(pnls))) if stddev > 0 else 0.0
    return SweepResult(
        config=config,
        n_windows=n_windows,
        n_decisions=result.decisions,
        n_trades=len(pnls),
        win_rate=result.win_rate,
        total_pnl_cents=sum(pnls),
        mean_pnl_per_trade=mean,
        pnl_stddev=stddev,
        sharpe=sharpe,
    )


def evaluate_config(
    config: SweepConfig,
    windows: Sequence[BacktestWindow],
    *,
    fee_model: KalshiFeeModel | None = None,
) -> SweepResult:
    """Run one config against one window-set; return the summary."""
    result = run_backtest(
        windows,
        strategy_factory=config.make_strategy,
        fee_model=fee_model or DEFAULT_FEE_MODEL,
    )
    return _summarize(result, config, n_windows=len(windows))


# -------------------- sweep across grid --------------------

def run_sweep(
    grid: Iterable[SweepConfig],
    windows: Sequence[BacktestWindow],
    *,
    fee_model: KalshiFeeModel | None = None,
) -> tuple[SweepResult, ...]:
    """Run every config in `grid` against the same windows.

    Returns results in input order; caller ranks via the relevant metric.
    """
    return tuple(
        evaluate_config(cfg, windows, fee_model=fee_model)
        for cfg in grid
    )


def rank_by(
    results: Sequence[SweepResult],
    metric: Literal["mean_pnl_per_trade", "total_pnl_cents", "sharpe"] = "mean_pnl_per_trade",
    *,
    min_trades: int = 0,
) -> tuple[SweepResult, ...]:
    """Sort sweep results best-first by the named metric.

    `min_trades` filters out configs with insufficient sample size — a
    config that did 1 lucky trade with 100c PnL shouldn't outrank a
    config that did 100 trades with 2c mean PnL.
    """
    filtered = [r for r in results if r.n_trades >= min_trades]
    return tuple(sorted(filtered, key=lambda r: getattr(r, metric), reverse=True))


# -------------------- OOS degradation guard --------------------

def check_oos_degradation(
    val: SweepResult,
    test: SweepResult,
    *,
    max_degradation_pct: float = 0.20,
    metric: Literal["mean_pnl_per_trade", "total_pnl_cents", "sharpe"] = "mean_pnl_per_trade",
) -> OosCheck:
    """Reject configs where OOS (test) degrades >max_degradation_pct vs val.

    Degradation is computed as `(val - test) / |val|`. A test value
    greater than val (test outperforms val) gives a negative degradation,
    which always passes (overperformance is fine; we're guarding against
    overfit).

    If val_metric is 0 or near-zero, any positive test metric counts as a
    pass; any non-positive test metric counts as a fail.
    """
    val_metric = getattr(val, metric)
    test_metric = getattr(test, metric)

    if abs(val_metric) < 1e-9:
        # Val metric is effectively zero — any non-positive test fails.
        passed = test_metric > 0
        reason = "val metric ~0; test must be positive"
        return OosCheck(
            passed=passed, metric_name=metric,
            val_metric=val_metric, test_metric=test_metric,
            degradation_pct=float("inf") if not passed else 0.0,
            max_degradation_pct=max_degradation_pct,
            reason=reason,
        )

    degradation_pct = (val_metric - test_metric) / abs(val_metric)
    passed = degradation_pct <= max_degradation_pct
    reason = (
        f"degradation {degradation_pct:.1%} within limit "
        f"{max_degradation_pct:.1%}"
        if passed
        else f"degradation {degradation_pct:.1%} exceeds limit "
             f"{max_degradation_pct:.1%}"
    )
    return OosCheck(
        passed=passed, metric_name=metric,
        val_metric=val_metric, test_metric=test_metric,
        degradation_pct=degradation_pct,
        max_degradation_pct=max_degradation_pct,
        reason=reason,
    )


# -------------------- end-to-end pipeline --------------------

@dataclass(frozen=True, slots=True)
class SweepReport:
    """Aggregate output of the full sweep pipeline."""
    split: CvSplit
    train_results: tuple[SweepResult, ...]
    val_results: tuple[SweepResult, ...]
    best_config: SweepConfig | None
    test_result: SweepResult | None
    oos: OosCheck | None


def run_full_pipeline(
    grid: Sequence[SweepConfig],
    windows: Sequence[BacktestWindow],
    *,
    train_fraction: float = 0.6,
    val_fraction: float = 0.2,
    test_fraction: float = 0.2,
    min_trades: int = 10,
    max_degradation_pct: float = 0.20,
    rank_metric: Literal["mean_pnl_per_trade", "total_pnl_cents", "sharpe"] = "mean_pnl_per_trade",
    fee_model: KalshiFeeModel | None = None,
) -> SweepReport:
    """Full sweep pipeline: split → sweep → rank → OOS check.

    Returns a SweepReport with everything you need to decide whether to
    ship the chosen config. If `oos.passed is False`, the strategy fails
    the playbook's deployment criterion and Sprint 2 should re-scope.
    """
    split = time_series_split(
        windows,
        train_fraction=train_fraction,
        val_fraction=val_fraction,
        test_fraction=test_fraction,
    )

    train_results = run_sweep(grid, split.train, fee_model=fee_model)
    val_results = run_sweep(grid, split.val, fee_model=fee_model)

    ranked_val = rank_by(val_results, metric=rank_metric, min_trades=min_trades)
    if not ranked_val:
        return SweepReport(
            split=split,
            train_results=train_results,
            val_results=val_results,
            best_config=None,
            test_result=None,
            oos=None,
        )
    best = ranked_val[0]
    test_result = evaluate_config(best.config, split.test, fee_model=fee_model)
    oos = check_oos_degradation(
        best, test_result,
        max_degradation_pct=max_degradation_pct,
        metric=rank_metric,
    )
    return SweepReport(
        split=split,
        train_results=train_results,
        val_results=val_results,
        best_config=best.config,
        test_result=test_result,
        oos=oos,
    )
