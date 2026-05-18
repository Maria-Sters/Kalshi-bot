"""Tests for the multi-source historical consensus external lookup.

Sprint 5 Step B. Validates:
  - lookup_consensus_at returns None on empty sources / no data
  - 1-source case: returns the source's close_price with 0 disagreement
  - 2-source agreement: returns mean with low disagreement_bps
  - 2-source disagreement: returns mean with high disagreement_bps
  - one-of-N sources missing: returns the present sources' mean
  - lookback semantics: a bar just outside the lookback is excluded
"""
from __future__ import annotations

import duckdb
import pytest

from phantom.backtest.loaders.binance_historical import (
    KlineRecord,
    insert_klines,
    open_binance_db,
)
from phantom.backtest.loaders.coinbase_historical import open_coinbase_db
from phantom.backtest.loaders.consensus_external import (
    ConsensusLookup,
    ExternalKlineSource,
    lookup_consensus_at,
)

# -------------------- fixtures --------------------


def _seed(
    conn: duckdb.DuckDBPyConnection,
    *,
    symbol: str,
    start_ms: int,
    prices: list[float],
    interval: str = "1m",
) -> None:
    """Seed N 1m bars at successive minute boundaries."""
    records = [
        KlineRecord(
            symbol=symbol, interval=interval,
            open_ms=start_ms + i * 60_000,
            open_price=p, high_price=p, low_price=p, close_price=p,
            volume=1.0,
        )
        for i, p in enumerate(prices)
    ]
    insert_klines(conn, records)


# -------------------- lookup_consensus_at --------------------


def test_empty_sources_returns_none() -> None:
    assert lookup_consensus_at([], 1_700_000_000_000) is None


def test_single_source_returns_price_and_zero_disagreement() -> None:
    """1-source consensus: price = source's close, disagreement = 0."""
    conn = open_binance_db(":memory:")
    try:
        _seed(conn, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0])
        src = ExternalKlineSource(
            conn=conn, symbol="BTCUSDT", name="binance",
        )
        # Target at the bar's open_ms — the bar is at or before target.
        result = lookup_consensus_at([src], 1_700_000_000_000)
        assert result == ConsensusLookup(
            price=90_000.0,
            contributing_sources=1,
            disagreement_bps=0,
            contributing_names=("binance",),
        )
    finally:
        conn.close()


def test_two_sources_close_agreement_low_bps() -> None:
    """Binance 90,000 + Coinbase 90,090 → mean 90,045, disagreement ~10 bps."""
    binance = open_binance_db(":memory:")
    coinbase = open_coinbase_db(":memory:")
    try:
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0])
        _seed(coinbase, symbol="BTC-USD",
              start_ms=1_700_000_000_000, prices=[90_090.0])
        sources = [
            ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
            ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
        ]
        result = lookup_consensus_at(sources, 1_700_000_000_000)
        assert result is not None
        assert result.contributing_sources == 2
        assert result.price == pytest.approx(90_045.0)
        # Max dev = 45 from mean 90045 → 45/90045 = ~0.05% = ~5 bps
        assert 0 < result.disagreement_bps < 20
        assert set(result.contributing_names) == {"binance", "coinbase"}
    finally:
        binance.close()
        coinbase.close()


def test_two_sources_large_disagreement_high_bps() -> None:
    """Binance 80,000 + Coinbase 100,000 → mean 90,000, ~1111 bps."""
    binance = open_binance_db(":memory:")
    coinbase = open_coinbase_db(":memory:")
    try:
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[80_000.0])
        _seed(coinbase, symbol="BTC-USD",
              start_ms=1_700_000_000_000, prices=[100_000.0])
        sources = [
            ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
            ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
        ]
        result = lookup_consensus_at(sources, 1_700_000_000_000)
        assert result is not None
        assert result.price == pytest.approx(90_000.0)
        # Max dev = 10_000 from mean 90_000 → 10000/90000 = ~11.1%
        # = ~1111 bps
        assert 1100 <= result.disagreement_bps <= 1120
    finally:
        binance.close()
        coinbase.close()


def test_one_source_missing_falls_back_to_others() -> None:
    """If Coinbase has a gap, consensus is Binance's price alone."""
    binance = open_binance_db(":memory:")
    coinbase = open_coinbase_db(":memory:")
    try:
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0])
        # Coinbase intentionally empty for this timestamp.
        sources = [
            ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
            ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
        ]
        result = lookup_consensus_at(sources, 1_700_000_000_000)
        assert result is not None
        assert result.contributing_sources == 1
        assert result.price == 90_000.0
        assert result.disagreement_bps == 0
        assert result.contributing_names == ("binance",)
    finally:
        binance.close()
        coinbase.close()


def test_all_sources_missing_returns_none() -> None:
    """When no source has data near the target, consensus is None."""
    binance = open_binance_db(":memory:")
    coinbase = open_coinbase_db(":memory:")
    try:
        # Seed bars FAR away from the lookup target.
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_500_000_000_000, prices=[80_000.0])
        _seed(coinbase, symbol="BTC-USD",
              start_ms=1_500_000_000_000, prices=[81_000.0])
        sources = [
            ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
            ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
        ]
        # Target way ahead; default 5-min lookback won't catch the seed.
        result = lookup_consensus_at(sources, 1_800_000_000_000)
        assert result is None
    finally:
        binance.close()
        coinbase.close()


def test_lookback_bar_just_outside_window_excluded() -> None:
    """A bar 6 min before target is outside default 5-min lookback."""
    binance = open_binance_db(":memory:")
    try:
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0])
        src = ExternalKlineSource(
            conn=binance, symbol="BTCUSDT", name="binance",
        )
        # Target 6 minutes after the seeded bar → outside 5-min lookback.
        result = lookup_consensus_at(
            [src], 1_700_000_000_000 + 6 * 60_000,
        )
        assert result is None
    finally:
        binance.close()


def test_lookback_bar_within_window_included() -> None:
    """A bar 4 min before target is inside default 5-min lookback."""
    binance = open_binance_db(":memory:")
    try:
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0])
        src = ExternalKlineSource(
            conn=binance, symbol="BTCUSDT", name="binance",
        )
        # Target 4 minutes after the bar.
        result = lookup_consensus_at(
            [src], 1_700_000_000_000 + 4 * 60_000,
        )
        assert result is not None
        assert result.price == 90_000.0
    finally:
        binance.close()


def test_explicit_lookback_overrides_default() -> None:
    """A 30-second lookback excludes a bar 1 min before target."""
    binance = open_binance_db(":memory:")
    try:
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0])
        src = ExternalKlineSource(
            conn=binance, symbol="BTCUSDT", name="binance",
        )
        # Target 1 minute after the bar; lookback=30s excludes it.
        result = lookup_consensus_at(
            [src], 1_700_000_000_000 + 60_000, lookback_ms=30_000,
        )
        assert result is None
    finally:
        binance.close()


def test_picks_most_recent_bar_in_lookback() -> None:
    """When 2 bars are within lookback, the latest (closest to target) wins."""
    binance = open_binance_db(":memory:")
    try:
        # Two bars: 90_000 at t=0, 90_100 at t=2min.
        _seed(binance, symbol="BTCUSDT",
              start_ms=1_700_000_000_000, prices=[90_000.0, 90_100.0])
        src = ExternalKlineSource(
            conn=binance, symbol="BTCUSDT", name="binance",
        )
        # Target 3 min after first bar → both within 5-min lookback.
        # Most recent wins → 90_100.
        result = lookup_consensus_at(
            [src], 1_700_000_000_000 + 3 * 60_000,
        )
        assert result is not None
        assert result.price == 90_100.0
    finally:
        binance.close()
