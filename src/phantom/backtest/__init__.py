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
from phantom.backtest.fills import FillSimulator, SimulatedFill
from phantom.backtest.harness import (
    BacktestResult,
    BacktestWindow,
    TickPoint,
    TradeRecord,
    run_backtest,
)

__all__ = [
    "BacktestResult",
    "BacktestWindow",
    "FillSimulator",
    "SimulatedFill",
    "TickPoint",
    "TradeRecord",
    "run_backtest",
]
