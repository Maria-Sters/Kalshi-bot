from __future__ import annotations

import math

import pytest

from phantom.backtest import (
    BacktestWindow,
    OosCheck,
    SweepConfig,
    SweepResult,
    SyntheticConfig,
    check_oos_degradation,
    evaluate_config,
    generate_synthetic_windows,
    rank_by,
    run_full_pipeline,
    run_sweep,
    time_series_split,
)

# -------------------- SweepConfig --------------------

def test_sweep_config_make_strategy_constructs_type1() -> None:
    cfg = SweepConfig()
    s = cfg.make_strategy()
    assert s.name == "type1_btc_window_open"


def test_sweep_config_passes_parameters_to_strategy() -> None:
    """The strategy should honor every field of SweepConfig."""
    cfg = SweepConfig(
        max_entry_price_cents=75,
        min_external_margin_pct=0.02,
        max_spread_cents=4,
        target_exit_cents=80,
        confidence_slope=15.0,
        confidence_cap=0.90,
    )
    s = cfg.make_strategy()
    assert s._max_entry_cents == 75
    assert s._min_margin == 0.02
    assert s._max_spread == 4
    assert s._target_exit == 80
    assert s._confidence_slope == 15.0
    assert s._confidence_cap == 0.90


# -------------------- time_series_split --------------------

def _windows(n: int) -> list[BacktestWindow]:
    ds = generate_synthetic_windows(n, SyntheticConfig(seed=0))
    return list(ds.windows)


def test_split_partitions_chronologically() -> None:
    ws = _windows(100)
    split = time_series_split(ws, train_fraction=0.6, val_fraction=0.2, test_fraction=0.2)
    assert len(split.train) == 60
    assert len(split.val) == 20
    assert len(split.test) == 20
    # Order preserved.
    assert split.train[0] is ws[0]
    assert split.test[-1] is ws[-1]


def test_split_rejects_fractions_not_summing_to_one() -> None:
    with pytest.raises(ValueError, match="fractions must sum"):
        time_series_split(_windows(10), train_fraction=0.5, val_fraction=0.2, test_fraction=0.2)


def test_split_rejects_negative_fraction() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        time_series_split(_windows(10), train_fraction=1.1, val_fraction=-0.05, test_fraction=-0.05)


def test_split_empty_windows() -> None:
    split = time_series_split([])
    assert split.train == ()
    assert split.val == ()
    assert split.test == ()


def test_split_handles_indivisible_sizes() -> None:
    """N=7 with 60/20/20 — rounding picks 4/1/2 or similar; total must equal 7."""
    ws = _windows(7)
    split = time_series_split(ws)
    total = len(split.train) + len(split.val) + len(split.test)
    assert total == 7


# -------------------- evaluate_config --------------------

def test_evaluate_config_returns_sweep_result_shape() -> None:
    cfg = SweepConfig()
    result = evaluate_config(cfg, _windows(20))
    assert isinstance(result, SweepResult)
    assert result.n_windows == 20
    assert result.n_decisions >= 0
    assert result.n_trades <= result.n_decisions  # trades ≤ decisions (some unfilled)


def test_evaluate_config_with_zero_trades_has_zero_sharpe() -> None:
    """When no trades happen, sharpe is 0 (not NaN)."""
    # All-restrictive config: 50% margin requirement is impossible.
    cfg = SweepConfig(min_external_margin_pct=0.5)
    result = evaluate_config(cfg, _windows(20))
    assert result.n_trades == 0
    assert result.sharpe == 0.0
    assert result.pnl_stddev == 0.0


# -------------------- run_sweep --------------------

def test_run_sweep_preserves_input_order() -> None:
    grid = [
        SweepConfig(min_external_margin_pct=0.005),
        SweepConfig(min_external_margin_pct=0.01),
        SweepConfig(min_external_margin_pct=0.02),
    ]
    results = run_sweep(grid, _windows(20))
    assert len(results) == 3
    assert [r.config.min_external_margin_pct for r in results] == [0.005, 0.01, 0.02]


def test_run_sweep_handles_empty_grid() -> None:
    assert run_sweep([], _windows(10)) == ()


def test_run_sweep_handles_empty_windows() -> None:
    results = run_sweep([SweepConfig()], [])
    assert len(results) == 1
    assert results[0].n_windows == 0


# -------------------- rank_by --------------------

def _result_with(mean_pnl: float = 0.0, n_trades: int = 100) -> SweepResult:
    return SweepResult(
        config=SweepConfig(), n_windows=100, n_decisions=n_trades,
        n_trades=n_trades, win_rate=0.5, total_pnl_cents=mean_pnl * n_trades,
        mean_pnl_per_trade=mean_pnl, pnl_stddev=1.0, sharpe=mean_pnl,
    )


def test_rank_by_mean_pnl_returns_best_first() -> None:
    results = [_result_with(2.0), _result_with(5.0), _result_with(-1.0)]
    ranked = rank_by(results, metric="mean_pnl_per_trade")
    assert [r.mean_pnl_per_trade for r in ranked] == [5.0, 2.0, -1.0]


def test_rank_by_filters_min_trades() -> None:
    results = [
        _result_with(mean_pnl=100.0, n_trades=1),  # huge but tiny sample
        _result_with(mean_pnl=5.0, n_trades=50),   # smaller but real
    ]
    ranked = rank_by(results, metric="mean_pnl_per_trade", min_trades=10)
    # The 1-trade outlier should be filtered out.
    assert len(ranked) == 1
    assert ranked[0].n_trades == 50


def test_rank_by_total_pnl_metric() -> None:
    a = _result_with(mean_pnl=1.0, n_trades=100)   # total=100
    b = _result_with(mean_pnl=5.0, n_trades=10)    # total=50
    ranked = rank_by([a, b], metric="total_pnl_cents")
    assert ranked[0] is a  # 100 > 50


# -------------------- check_oos_degradation --------------------

def test_oos_pass_when_test_close_to_val() -> None:
    val = _result_with(mean_pnl=10.0, n_trades=100)
    test = _result_with(mean_pnl=8.5, n_trades=30)  # 15% degradation
    check = check_oos_degradation(val, test, max_degradation_pct=0.20)
    assert isinstance(check, OosCheck)
    assert check.passed is True
    assert math.isclose(check.degradation_pct, 0.15)


def test_oos_fail_when_test_drops_too_much() -> None:
    val = _result_with(mean_pnl=10.0, n_trades=100)
    test = _result_with(mean_pnl=5.0, n_trades=30)  # 50% degradation
    check = check_oos_degradation(val, test, max_degradation_pct=0.20)
    assert check.passed is False
    assert math.isclose(check.degradation_pct, 0.50)
    assert "exceeds" in check.reason


def test_oos_pass_when_test_outperforms_val() -> None:
    """Negative degradation (test > val) always passes."""
    val = _result_with(mean_pnl=5.0, n_trades=100)
    test = _result_with(mean_pnl=8.0, n_trades=30)
    check = check_oos_degradation(val, test, max_degradation_pct=0.20)
    assert check.passed is True
    assert check.degradation_pct < 0


def test_oos_when_val_is_zero_requires_positive_test() -> None:
    val = _result_with(mean_pnl=0.0, n_trades=100)
    pos_test = _result_with(mean_pnl=2.0, n_trades=30)
    neg_test = _result_with(mean_pnl=-1.0, n_trades=30)
    assert check_oos_degradation(val, pos_test).passed is True
    assert check_oos_degradation(val, neg_test).passed is False


# -------------------- run_full_pipeline --------------------

def test_full_pipeline_produces_report() -> None:
    grid = [
        SweepConfig(min_external_margin_pct=0.001, max_entry_price_cents=85),
        SweepConfig(min_external_margin_pct=0.005, max_entry_price_cents=85),
    ]
    ds = generate_synthetic_windows(60, SyntheticConfig(seed=42))
    report = run_full_pipeline(
        grid, ds.windows, min_trades=1, max_degradation_pct=0.50,
    )
    assert len(report.split.train) == 36  # 60% of 60
    assert len(report.split.val) == 12
    assert len(report.split.test) == 12
    assert len(report.train_results) == 2
    assert len(report.val_results) == 2


def test_full_pipeline_picks_winner_when_data_exists() -> None:
    """High-slope configs + wider threshold drift -> trades happen in val/test."""
    grid = [
        SweepConfig(min_external_margin_pct=0.001, confidence_slope=25.0),
        SweepConfig(min_external_margin_pct=0.005, confidence_slope=25.0),
    ]
    ds = generate_synthetic_windows(
        200, SyntheticConfig(seed=42, threshold_drift_pct=0.03),
    )
    report = run_full_pipeline(
        grid, ds.windows, min_trades=1, max_degradation_pct=2.0,
    )
    assert report.best_config is not None
    assert report.test_result is not None
    assert report.oos is not None


def test_full_pipeline_returns_empty_when_no_config_meets_min_trades() -> None:
    """If min_trades is impossibly high, the report has no winner."""
    grid = [SweepConfig()]
    ds = generate_synthetic_windows(20, SyntheticConfig(seed=0))
    report = run_full_pipeline(
        grid, ds.windows, min_trades=10_000, max_degradation_pct=0.20,
    )
    assert report.best_config is None
    assert report.test_result is None
    assert report.oos is None


def test_full_pipeline_oos_check_runs_on_winner() -> None:
    """The OOS check uses the val-ranked winner — verify integration."""
    grid = [SweepConfig(min_external_margin_pct=0.001, confidence_slope=25.0)]
    ds = generate_synthetic_windows(
        200, SyntheticConfig(seed=1, threshold_drift_pct=0.03),
    )
    report = run_full_pipeline(
        grid, ds.windows, min_trades=1, max_degradation_pct=2.0,  # loose
    )
    assert report.oos is not None
    assert report.oos.metric_name == "mean_pnl_per_trade"
