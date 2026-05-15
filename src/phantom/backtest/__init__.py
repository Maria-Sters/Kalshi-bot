"""Event-driven backtest harness.

The strategy interface (Sprint 2 Day 1-2) is `on_event(event, view) ->
tuple[Action, ...]`. The harness drives a strategy through a sequence
of `WindowOpen -> Tick* -> Fill* -> WindowClose` events sourced from
historical data (Sprint 1's Parquet recordings or DuckDB backfills).

The contract test (Day 1-2) forbids the strategy module from importing
asyncio, time, or any kalshi.* runtime — that's what makes backtest ==
live. Same strategy class, same `MarketView` shape, byte-identical
decisions.

Day 6-7 ships the synthetic-data path. Real DuckDB / Parquet loaders
arrive in Day 8 when the sweep needs them.
"""
from phantom.backtest.cohorts import (
    Cohort,
    CohortStats,
    negative_cohorts,
    split_by,
    split_by_hour_of_day,
    split_by_session,
    split_by_weekday_weekend,
)
from phantom.backtest.fills import FillSimulator, SimulatedFill
from phantom.backtest.harness import (
    BacktestResult,
    BacktestWindow,
    TickPoint,
    TradeRecord,
    run_backtest,
)
from phantom.backtest.loaders import (
    HybridConfig,
    HybridDataset,
    HybridWindowMeta,
    ParquetDataset,
    ParquetLoaderConfig,
    ParquetWindowMeta,
    RealKalshiConfig,
    RealKalshiDataset,
    RealKalshiWindowMeta,
    generate_hybrid_windows,
    generate_parquet_windows,
    generate_real_kalshi_windows,
)
from phantom.backtest.sweep import (
    CohortReport,
    CvSplit,
    OosCheck,
    SweepConfig,
    SweepReport,
    SweepResult,
    check_oos_degradation,
    evaluate_config,
    rank_by,
    run_full_pipeline,
    run_sweep,
    time_series_split,
)
from phantom.backtest.synthetic import (
    SyntheticConfig,
    SyntheticDataset,
    SyntheticWindowMeta,
    generate_synthetic_windows,
    windows_by_resolution,
)

__all__ = [
    "BacktestResult",
    "BacktestWindow",
    "Cohort",
    "CohortReport",
    "CohortStats",
    "CvSplit",
    "FillSimulator",
    "HybridConfig",
    "HybridDataset",
    "HybridWindowMeta",
    "OosCheck",
    "ParquetDataset",
    "ParquetLoaderConfig",
    "ParquetWindowMeta",
    "RealKalshiConfig",
    "RealKalshiDataset",
    "RealKalshiWindowMeta",
    "SimulatedFill",
    "SweepConfig",
    "SweepReport",
    "SweepResult",
    "SyntheticConfig",
    "SyntheticDataset",
    "SyntheticWindowMeta",
    "TickPoint",
    "TradeRecord",
    "check_oos_degradation",
    "evaluate_config",
    "generate_hybrid_windows",
    "generate_parquet_windows",
    "generate_real_kalshi_windows",
    "generate_synthetic_windows",
    "negative_cohorts",
    "rank_by",
    "run_backtest",
    "run_full_pipeline",
    "run_sweep",
    "split_by",
    "split_by_hour_of_day",
    "split_by_session",
    "split_by_weekday_weekend",
    "time_series_split",
    "windows_by_resolution",
]
