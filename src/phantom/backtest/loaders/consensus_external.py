"""Multi-source consensus external price lookup for the backtest loader.

Sprint 5 Step B. The kalshi_db loader's v1 used Binance as the sole
external BTC reference. Kalshi settles on CF Benchmarks BRTI which is
a multi-exchange index that does NOT include Binance. The v1 external
was therefore structurally biased away from what Kalshi actually
settles on.

This module provides the historical-lookup analog of Sprint 2's live
`ConsensusExternalSource`. Given a list of historical kline DBs
(Binance, Coinbase, future Kraken/Bitstamp), it returns a consensus
price at a target timestamp - the mean of all sources with data at
that point, plus disagreement metadata.

Both Binance and Coinbase historical loaders write to schemas with
identical `klines` table shape (the Coinbase loader was deliberately
modeled on Binance for this reason). So one `read_klines` works
against either source DB - we just need to pair it with the right
(symbol, interval).

Tests: covered alongside the kalshi_db loader's integration tests
plus dedicated unit tests in tests/test_loaders_consensus_external.py.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import duckdb

from phantom.backtest.loaders.binance_historical import (
    DEFAULT_INTERVAL,
    read_klines,
)


@dataclass(frozen=True, slots=True)
class ExternalKlineSource:
    """One historical kline source available to consensus lookup.

    Both Binance (`BTCUSDT` on `data/binance.duckdb`) and Coinbase
    (`BTC-USD` on `data/coinbase.duckdb`) use the same schema, so a
    single read_klines path serves both. The `name` field is used
    purely for diagnostics / logging.
    """
    conn: duckdb.DuckDBPyConnection
    symbol: str
    interval: str = DEFAULT_INTERVAL
    name: str = ""


@dataclass(frozen=True, slots=True)
class ConsensusLookup:
    """The result of a consensus price lookup at a target timestamp."""
    price: float                # mean close_price across contributing sources
    contributing_sources: int   # how many sources had data at this timestamp
    disagreement_bps: int       # max abs bp deviation from mean (0 if 1 source)
    contributing_names: tuple[str, ...]  # for logging / per-source diagnostics


def lookup_consensus_at(
    sources: Sequence[ExternalKlineSource],
    target_ms: int,
    *,
    lookback_ms: int = 5 * 60_000,
) -> ConsensusLookup | None:
    """Look up consensus price at `target_ms` across the given sources.

    For each source we read the most recent bar at or before
    `target_ms`, walking back up to `lookback_ms`. Then the consensus
    price is the mean across all sources that had a bar in the
    lookback window. `disagreement_bps` is the max absolute deviation
    of any single source's price from the mean, in basis points
    (1 bp = 0.01%). With one source, disagreement is 0 by definition.

    Returns `None` if no source has data within the lookback window.
    This is the same "skip this window" signal that the v1 loader
    used when Binance data was missing.

    Why mean (not median): with 2 sources, median == mean. With 3+
    sources, an outlier can mislead either; we use mean + report
    disagreement so the caller can decide whether to trust the value.
    """
    if not sources:
        return None

    contributions: list[tuple[float, str]] = []
    for src in sources:
        bars = read_klines(
            src.conn, src.symbol,
            target_ms - lookback_ms, target_ms,
            interval=src.interval,
        )
        if not bars:
            continue
        # `bars` is ordered ascending by open_ms; the most recent
        # at/before target_ms is the last element.
        latest = bars[-1]
        contributions.append((latest.close_price, src.name))

    if not contributions:
        return None

    prices = [p for p, _ in contributions]
    names = tuple(n for _, n in contributions)
    mean_price = sum(prices) / len(prices)

    if len(prices) > 1 and mean_price > 0:
        max_dev = max(abs(p - mean_price) for p in prices)
        disagreement_bps = int((max_dev / mean_price) * 10_000)
    else:
        disagreement_bps = 0

    return ConsensusLookup(
        price=mean_price,
        contributing_sources=len(prices),
        disagreement_bps=disagreement_bps,
        contributing_names=names,
    )
