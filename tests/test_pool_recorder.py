"""Tests for the Parquet tick recorder.

Each test writes real Parquet to a tmp_path and reads back via pyarrow to
verify the schema + content. No mocking the disk layer — that's the point.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from phantom.kalshi.pool.config import PoolConfig
from phantom.kalshi.pool.frame import AcceptedTick
from phantom.kalshi.pool.recorder import (
    SCHEMA,
    ParquetRecorder,
    _row_from_tick,
    _safe_dir_name,
)


def _tick(
    seq: int,
    *,
    market: str = "KXBTC-X",
    conn_id: str = "c0",
    received_at: float = 100.0,
    yes_bid: int | None = 50,
    yes_ask: int | None = 51,
    frame_type: str = "orderbook_delta",
) -> AcceptedTick:
    return AcceptedTick(
        conn_id=conn_id,
        received_at=received_at,
        market_ticker=market,
        sequence=seq,
        payload={
            "type": frame_type,
            "msg": {
                "market_ticker": market,
                "seq": seq,
                "yes_bid": yes_bid,
                "yes_ask": yes_ask,
            },
        },
    )


def _make_recorder(
    tmp_path: Path,
    *,
    flush_rows: int = 3,
    flush_seconds: float = 100.0,
    wall_clock_ms: int = 1715702400000,
) -> tuple[ParquetRecorder, asyncio.Queue]:
    queue: asyncio.Queue[AcceptedTick] = asyncio.Queue()
    config = PoolConfig(
        recorder_flush_rows=flush_rows,
        recorder_flush_seconds=flush_seconds,
    )
    rec = ParquetRecorder(
        source=queue,
        output_dir=tmp_path,
        config=config,
        wall_clock_ms=lambda: wall_clock_ms,
    )
    return rec, queue


def _read_all_parquet(root: Path) -> list[dict]:
    rows: list[dict] = []
    for p in sorted(root.rglob("*.parquet")):
        for row in pq.read_table(p).to_pylist():
            rows.append(row)
    return rows


# -------------------- _row_from_tick --------------------

def test_row_from_tick_basic_shape() -> None:
    tick = _tick(seq=5)
    row = _row_from_tick(tick, recorded_at_ms=9999)
    assert row["recorded_at_ms"] == 9999
    assert row["conn_id"] == "c0"
    assert row["market_ticker"] == "KXBTC-X"
    assert row["sequence"] == 5
    assert row["frame_type"] == "orderbook_delta"
    assert row["yes_bid_cents"] == 50
    assert row["yes_ask_cents"] == 51
    payload = json.loads(row["payload_json"])
    assert payload["msg"]["seq"] == 5


def test_row_from_tick_handles_null_bid_ask() -> None:
    tick = _tick(seq=1, yes_bid=None, yes_ask=None)
    row = _row_from_tick(tick, 0)
    assert row["yes_bid_cents"] is None
    assert row["yes_ask_cents"] is None


def test_row_from_tick_handles_garbage_bid() -> None:
    """Non-numeric bid/ask values should not crash; pass through as None."""
    tick = AcceptedTick(
        conn_id="c0", received_at=0.0, market_ticker="M", sequence=1,
        payload={
            "type": "orderbook_delta",
            "msg": {"market_ticker": "M", "seq": 1,
                    "yes_bid": "garbage", "yes_ask": "junk"},
        },
    )
    row = _row_from_tick(tick, 0)
    assert row["yes_bid_cents"] is None
    assert row["yes_ask_cents"] is None


# -------------------- _safe_dir_name --------------------

def test_safe_dir_name_preserves_kalshi_ticker_shape() -> None:
    assert _safe_dir_name("KXBTC-26MAY1417-T90749.99") == "KXBTC-26MAY1417-T90749.99"


def test_safe_dir_name_replaces_unsafe_chars() -> None:
    # `.` is preserved because Kalshi tickers contain it (e.g. T90749.99).
    # Slashes are replaced — that's the path-traversal guard.
    assert _safe_dir_name("foo/../bar") == "foo_.._bar"
    assert _safe_dir_name("a b c") == "a_b_c"
    assert _safe_dir_name("../etc/passwd") == ".._etc_passwd"


def test_safe_dir_name_blocks_path_traversal_via_slash() -> None:
    """Slashes (the only way to escape a directory) are always replaced."""
    assert "/" not in _safe_dir_name("foo/bar")
    assert "\\" not in _safe_dir_name("foo\\bar")


def test_safe_dir_name_empty_returns_unknown() -> None:
    assert _safe_dir_name("") == "unknown"


# -------------------- ParquetRecorder behavior --------------------

async def test_flush_writes_one_partition_per_market(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path, flush_rows=10)
    await queue.put(_tick(seq=1, market="A"))
    await queue.put(_tick(seq=2, market="A"))
    await queue.put(_tick(seq=1, market="B"))
    rows = await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    assert rows == 3
    # Two partitions: market=A and market=B
    dirs = sorted(p.name for p in tmp_path.rglob("market=*") if p.is_dir())
    assert dirs == ["market=A", "market=B"]


async def test_flush_triggers_on_row_count(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path, flush_rows=2)
    await queue.put(_tick(seq=1))
    await queue.put(_tick(seq=2))
    await queue.put(_tick(seq=3))
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    # Two flushes expected: first at row 2 (1 part), then drain on idle (1 part).
    parts = sorted(tmp_path.rglob("*.parquet"))
    assert len(parts) >= 1
    rows = _read_all_parquet(tmp_path)
    assert {r["sequence"] for r in rows} == {1, 2, 3}


async def test_atomic_rename_no_tmp_files_after_flush(tmp_path: Path) -> None:
    """Final state must have only `.parquet` files, no `.tmp` leftovers."""
    rec, queue = _make_recorder(tmp_path)
    await queue.put(_tick(seq=1))
    await queue.put(_tick(seq=2))
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    tmps = list(tmp_path.rglob("*.tmp"))
    assert tmps == []
    parts = list(tmp_path.rglob("*.parquet"))
    assert len(parts) >= 1


async def test_parquet_schema_matches_expected(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path)
    await queue.put(_tick(seq=1))
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    parts = list(tmp_path.rglob("*.parquet"))
    assert parts, "expected at least one parquet file"
    # Use ParquetFile, not read_table — read_table on a hive-partitioned
    # path adds the partition columns ('date', 'market') to the schema.
    pf = pq.ParquetFile(parts[0])
    file_schema = pf.schema_arrow
    assert file_schema.names == SCHEMA.names
    assert file_schema.field("sequence").type == SCHEMA.field("sequence").type
    assert file_schema.field("yes_bid_cents").type == SCHEMA.field("yes_bid_cents").type


async def test_recorder_writes_rows_readable_round_trip(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path)
    sent = [_tick(seq=i, market="KXBTC-X") for i in range(1, 6)]
    for t in sent:
        await queue.put(t)
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    rows = _read_all_parquet(tmp_path)
    assert len(rows) == 5
    assert sorted(r["sequence"] for r in rows) == [1, 2, 3, 4, 5]
    assert all(r["conn_id"] == "c0" for r in rows)
    assert all(r["yes_bid_cents"] == 50 for r in rows)


async def test_empty_flush_is_noop(tmp_path: Path) -> None:
    rec, _queue = _make_recorder(tmp_path)
    written = await rec._flush()
    assert written == 0
    assert not list(tmp_path.rglob("*.parquet"))


async def test_close_drains_remaining_buffer(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path, flush_rows=100)  # never row-flush
    await queue.put(_tick(seq=1))
    await queue.put(_tick(seq=2))
    # Drain into buffer but don't reach flush threshold.
    await rec.run_until_idle(max_idle_seconds=0.05)
    # run_until_idle does a final flush on idle timeout, so all should be on disk.
    rows = _read_all_parquet(tmp_path)
    assert len(rows) == 2


async def test_partition_path_layout(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path)
    await queue.put(_tick(seq=1, market="KXBTC-X"))
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    # Expect path: <tmp>/date=YYYY-MM-DD/market=KXBTC-X/part-NNNNNN.parquet
    parts = list(tmp_path.rglob("*.parquet"))
    assert len(parts) == 1
    p = parts[0]
    assert p.parent.name == "market=KXBTC-X"
    assert p.parent.parent.name.startswith("date=")
    assert p.name == "part-000000.parquet"


async def test_part_sequence_increments_per_partition(tmp_path: Path) -> None:
    """Two flushes to the same (date, market) write part-000000 then part-000001."""
    rec, queue = _make_recorder(tmp_path, flush_rows=1)
    await queue.put(_tick(seq=1))
    await queue.put(_tick(seq=2))
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    parts = sorted(p.name for p in tmp_path.rglob("*.parquet"))
    assert parts == ["part-000000.parquet", "part-000001.parquet"]


async def test_buffered_count_reflects_unflushed_ticks(tmp_path: Path) -> None:
    rec, queue = _make_recorder(tmp_path, flush_rows=10)
    await queue.put(_tick(seq=1))
    await queue.put(_tick(seq=2))
    # Pull manually so we don't trigger run_until_idle's terminal flush.
    rec._buffer.append(await queue.get())
    rec._buffer.append(await queue.get())
    assert rec.buffered_count == 2
    await rec.aclose()


async def test_recorder_is_async_context_manager(tmp_path: Path) -> None:
    queue: asyncio.Queue[AcceptedTick] = asyncio.Queue()
    config = PoolConfig(recorder_flush_rows=10)
    await queue.put(_tick(seq=1))
    async with ParquetRecorder(
        source=queue, output_dir=tmp_path, config=config,
    ) as rec:
        await rec.run_until_idle(max_idle_seconds=0.05)
    parts = list(tmp_path.rglob("*.parquet"))
    assert len(parts) == 1


@pytest.mark.parametrize("n", [1, 10, 100, 500])
async def test_recorder_handles_various_batch_sizes(tmp_path: Path, n: int) -> None:
    rec, queue = _make_recorder(tmp_path, flush_rows=50)
    for i in range(1, n + 1):
        await queue.put(_tick(seq=i))
    await rec.run_until_idle(max_idle_seconds=0.1)
    await rec.aclose()
    rows = _read_all_parquet(tmp_path)
    assert len(rows) == n
    assert sorted(r["sequence"] for r in rows) == list(range(1, n + 1))
