"""Real-data loaders for Sprint 3 hybrid backtest.

Loaders convert external historical data into shapes the Sprint 2 backtest
harness understands. Day 1-2 ships the Binance historical kline puller;
Day 3 adds the hybrid window generator that combines real BTC prices
with Sprint 2's synthesized Kalshi orderbook.

Why a separate `loaders/` package: the contract test forbids `strategy/`
and `signals/` from importing httpx/asyncio/time. Loaders need all of
them. Keeping loaders here keeps the strategy package clean.
"""
from phantom.backtest.loaders.binance_historical import (
    BinanceHistoricalClient,
    KlineRecord,
    fetch_range_to_cache,
    get_last_fetched_ms,
    insert_klines,
    iter_klines,
    open_binance_db,
    read_klines,
    upsert_progress,
)
from phantom.backtest.loaders.hybrid import (
    HybridConfig,
    HybridDataset,
    HybridWindowMeta,
    generate_hybrid_windows,
)
from phantom.backtest.loaders.kalshi_db import (
    RealKalshiConfig,
    RealKalshiDataset,
    RealKalshiWindowMeta,
    datehour_to_close_ms,
    generate_real_kalshi_windows,
)
from phantom.backtest.loaders.parquet_recorder import (
    ParquetDataset,
    ParquetLoaderConfig,
    ParquetWindowMeta,
    generate_parquet_windows,
)

__all__ = [
    "BinanceHistoricalClient",
    "HybridConfig",
    "HybridDataset",
    "HybridWindowMeta",
    "KlineRecord",
    "ParquetDataset",
    "ParquetLoaderConfig",
    "ParquetWindowMeta",
    "RealKalshiConfig",
    "RealKalshiDataset",
    "RealKalshiWindowMeta",
    "datehour_to_close_ms",
    "fetch_range_to_cache",
    "generate_hybrid_windows",
    "generate_parquet_windows",
    "generate_real_kalshi_windows",
    "get_last_fetched_ms",
    "insert_klines",
    "iter_klines",
    "open_binance_db",
    "read_klines",
    "upsert_progress",
]
