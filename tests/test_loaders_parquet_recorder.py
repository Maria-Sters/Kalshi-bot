"""Sprint 4 Day 4 — live-recorder Parquet loader tests.

Strategy: write minimal Parquet fixtures matching Sprint 1's recorder
schema into a tmp_path; verify the loader reads them, filters nulls,
groups by ticker, and produces `BacktestWindow`s.
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from phantom.backtest import (
    ParquetDataset,
    ParquetLoaderConfig,
    SweepConfig,
    generate_parquet_windows,
    run_backtest,
)
from phantom.backtest.loaders import (
    KlineRecord,
    insert_klines,
    open_binance_db,
)
from phantom.kalshi.pool.recorder import SCHEMA as RECORDER_SCHEMA

# -------------------- fixture helpers --------------------

def _at(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000
    )


def _write_partition(
    root: Path,
    *,
    date: str,
    market: str,
    rows: list[dict],
    part_seq: int = 0,
) -> Path:
    """Write one Parquet file matching Sprint 1 recorder layout/schema.

    Layout: {root}/date={date}/market={market}/part-NNNNNN.parquet
    """
    part_dir = root / f"date={date}" / f"market={market}"
    part_dir.mkdir(parents=True, exist_ok=True)
    path = part_dir / f"part-{part_seq:06d}.parquet"
    table = pa.Table.from_pylist(rows, schema=RECORDER_SCHEMA)
    pq.write_table(table, path, compression="snappy")
    return path


def _row(
    *,
    market_ticker: str,
    recorded_at_ms: int,
    sequence: int,
    yes_bid_cents: int | None,
    yes_ask_cents: int | None,
    conn_id: str = "conn-0",
    frame_type: str = "orderbook_snapshot",
    payload_json: str = "{}",
) -> dict:
    return {
        "recorded_at_ms": recorded_at_ms,
        "conn_id": conn_id,
        "market_ticker": market_ticker,
        "sequence": sequence,
        "frame_type": frame_type,
        "yes_bid_cents": yes_bid_cents,
        "yes_ask_cents": yes_ask_cents,
        "payload_json": payload_json,
    }


def _seed_binance(
    conn,
    start_ms: int,
    bar_count: int,
    *,
    prices: list[float] | None = None,
) -> None:
    if prices is None:
        prices = [90_000.0] * bar_count
    assert len(prices) == bar_count
    records = [
        KlineRecord(
            symbol="BTCUSDT", interval="1m",
            open_ms=start_ms + i * 60_000,
            open_price=p, high_price=p, low_price=p, close_price=p,
            volume=1.0,
        )
        for i, p in enumerate(prices)
    ]
    insert_klines(conn, records)


# -------------------- empty / missing root --------------------

def test_missing_root_returns_empty_dataset(tmp_path: Path) -> None:
    binance = open_binance_db(":memory:")
    ds = generate_parquet_windows(
        tmp_path / "does-not-exist", binance,
        _at(2026, 5, 1), _at(2026, 5, 14),
    )
    assert isinstance(ds, ParquetDataset)
    assert ds.windows == ()
    assert ds.metas == ()


def test_empty_root_returns_empty_dataset(tmp_path: Path) -> None:
    """A directory exists but contains no Parquet files."""
    binance = open_binance_db(":memory:")
    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 1), _at(2026, 5, 14),
    )
    assert ds.windows == ()


def test_inverted_range_raises_value_error(tmp_path: Path) -> None:
    binance = open_binance_db(":memory:")
    with pytest.raises(ValueError, match=">"):
        generate_parquet_windows(
            tmp_path, binance, _at(2026, 5, 14), _at(2026, 5, 1),
        )


def test_bad_config_values_raise(tmp_path: Path) -> None:
    binance = open_binance_db(":memory:")
    with pytest.raises(ValueError, match="window_seconds"):
        generate_parquet_windows(
            tmp_path, binance, _at(2026, 5, 1), _at(2026, 5, 14),
            config=ParquetLoaderConfig(window_seconds=0),
        )
    with pytest.raises(ValueError, match="min_ticks_per_window"):
        generate_parquet_windows(
            tmp_path, binance, _at(2026, 5, 1), _at(2026, 5, 14),
            config=ParquetLoaderConfig(min_ticks_per_window=0),
        )


# -------------------- happy path --------------------

def test_happy_path_one_market_produces_window(tmp_path: Path) -> None:
    """One settled KXBTC market with 5 real recorded ticks + Binance coverage."""
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    rows = [
        _row(
            market_ticker=ticker,
            recorded_at_ms=open_ms + (i + 1) * 600_000,
            sequence=i + 1,
            yes_bid_cents=45 + i * 5,  # rising bid
            yes_ask_cents=46 + i * 5,
        )
        for i in range(5)
    ]
    _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(
        binance, open_ms - 5 * 60_000, bar_count=90,
        prices=[90_000.0 + i * 50 for i in range(90)],  # rising → resolution=yes
    )

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert w.market_ticker == ticker
    assert len(w.ticks) == 5
    # Real bid/ask preserved (not synthesized).
    assert w.ticks[0].yes_bid_cents == 45
    assert w.ticks[0].yes_ask_cents == 46
    assert w.ticks[-1].yes_bid_cents == 65
    assert w.resolution == "yes"
    # n_recorded_ticks reflects the 5 real recorded snapshots.
    assert ds.metas[0].n_recorded_ticks == 5


def test_null_bid_ask_frames_are_filtered(tmp_path: Path) -> None:
    """Frames with null yes_bid or null yes_ask are dropped at the SQL layer."""
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    rows = [
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 100_000,
             sequence=1, yes_bid_cents=49, yes_ask_cents=51),
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 200_000,
             sequence=2, yes_bid_cents=None, yes_ask_cents=51),  # null bid → dropped
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 300_000,
             sequence=3, yes_bid_cents=50, yes_ask_cents=None),  # null ask → dropped
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 400_000,
             sequence=4, yes_bid_cents=50, yes_ask_cents=52),
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 500_000,
             sequence=5, yes_bid_cents=51, yes_ask_cents=53),
    ]
    _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    # Only 3 of the 5 frames had complete bid+ask.
    assert len(ds.windows[0].ticks) == 3
    sequences = [t.sequence for t in ds.windows[0].ticks]
    assert sequences == [1, 4, 5]


def test_crossed_book_frames_are_filtered(tmp_path: Path) -> None:
    """Frames where yes_bid >= yes_ask are dropped (data quality issue)."""
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    rows = [
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 100_000,
             sequence=1, yes_bid_cents=49, yes_ask_cents=51),  # ok
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 200_000,
             sequence=2, yes_bid_cents=51, yes_ask_cents=51),  # crossed (equal) → dropped
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 300_000,
             sequence=3, yes_bid_cents=55, yes_ask_cents=50),  # crossed (inverted) → dropped
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 400_000,
             sequence=4, yes_bid_cents=50, yes_ask_cents=52),  # ok
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 500_000,
             sequence=5, yes_bid_cents=51, yes_ask_cents=53),  # ok
    ]
    _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows[0].ticks) == 3
    assert [t.sequence for t in ds.windows[0].ticks] == [1, 4, 5]


def test_insufficient_ticks_skips_market(tmp_path: Path) -> None:
    """A market with fewer than min_ticks_per_window real frames is skipped."""
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    rows = [
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 100_000,
             sequence=1, yes_bid_cents=49, yes_ask_cents=51),
        _row(market_ticker=ticker, recorded_at_ms=open_ms + 200_000,
             sequence=2, yes_bid_cents=50, yes_ask_cents=52),
    ]
    _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        config=ParquetLoaderConfig(min_ticks_per_window=3),
    )
    assert ds.windows == ()


def test_unparseable_tickers_skipped(tmp_path: Path) -> None:
    """B-prefix range markets and non-KXBTC tickers don't produce windows."""
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000

    valid = "KXBTC-26MAY1417-T90000.00"
    b_prefix = "KXBTC-26MAY1417-B90000"
    non_btc = "KXSPX-26MAY1417-T5000.00"

    for ticker in (valid, b_prefix, non_btc):
        rows = [
            _row(market_ticker=ticker, recorded_at_ms=open_ms + (i + 1) * 600_000,
                 sequence=i + 1, yes_bid_cents=49 + i, yes_ask_cents=51 + i)
            for i in range(5)
        ]
        _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert [w.market_ticker for w in ds.windows] == [valid]


def test_multiple_markets_produce_multiple_windows(tmp_path: Path) -> None:
    """Two settled markets in the range → two BacktestWindows."""
    close1 = _at(2026, 5, 14, 17)
    close2 = _at(2026, 5, 14, 18)
    open1 = close1 - 3_600_000
    open2 = close2 - 3_600_000
    t1 = "KXBTC-26MAY1417-T90000.00"
    t2 = "KXBTC-26MAY1418-T90100.00"

    for ticker, om in [(t1, open1), (t2, open2)]:
        rows = [
            _row(market_ticker=ticker, recorded_at_ms=om + (i + 1) * 600_000,
                 sequence=i + 1, yes_bid_cents=49, yes_ask_cents=51)
            for i in range(5)
        ]
        _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(
        binance, open1 - 5 * 60_000,
        bar_count=180,  # cover ~3 hours
    )

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 19),
    )
    assert sorted(w.market_ticker for w in ds.windows) == [t1, t2]


def test_no_binance_coverage_skips_market(tmp_path: Path) -> None:
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    rows = [
        _row(market_ticker=ticker, recorded_at_ms=open_ms + (i + 1) * 600_000,
             sequence=i + 1, yes_bid_cents=49, yes_ask_cents=51)
        for i in range(5)
    ]
    _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")  # empty

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows == ()


def test_close_ms_outside_range_skips_market(tmp_path: Path) -> None:
    """A market whose close_ms is outside [start_ms, end_ms] is skipped."""
    in_close = _at(2026, 5, 14, 17)
    out_close = _at(2026, 5, 15, 17)  # 24h after end_ms
    in_open = in_close - 3_600_000
    out_open = out_close - 3_600_000

    in_ticker = "KXBTC-26MAY1417-T90000.00"
    out_ticker = "KXBTC-26MAY1517-T90000.00"

    for ticker, om in [(in_ticker, in_open), (out_ticker, out_open)]:
        rows = [
            _row(market_ticker=ticker, recorded_at_ms=om + (i + 1) * 600_000,
                 sequence=i + 1, yes_bid_cents=49, yes_ask_cents=51)
            for i in range(5)
        ]
        _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(binance, in_open - 5 * 60_000, 90)

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert [w.market_ticker for w in ds.windows] == [in_ticker]


# -------------------- harness integration --------------------

def test_parquet_windows_run_through_existing_harness(tmp_path: Path) -> None:
    """Sanity: real-recorder windows are shape-compatible with run_backtest."""
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    rows = [
        _row(market_ticker=ticker, recorded_at_ms=open_ms + (i + 1) * 600_000,
             sequence=i + 1, yes_bid_cents=49, yes_ask_cents=51)
        for i in range(5)
    ]
    _write_partition(tmp_path, date="2026-05-14", market=ticker, rows=rows)

    binance = open_binance_db(":memory:")
    _seed_binance(
        binance, open_ms - 5 * 60_000, 90,
        prices=[91_000.0 + i * 20 for i in range(90)],
    )

    ds = generate_parquet_windows(
        tmp_path, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    cfg = SweepConfig(min_external_margin_pct=0.001, confidence_slope=25.0)
    result = run_backtest(ds.windows, strategy_factory=cfg.make_strategy)
    assert result.windows_replayed == 1
