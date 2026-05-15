"""Parquet tick recorder.

Subscribes to a `Queue[AcceptedTick]` (typically `pool.output`), batches
ticks in memory, and flushes them to partitioned Parquet on disk via a
dedicated thread pool.

Architect directive: do NOT use `asyncio.to_thread` for the flush —
that uses the default executor which is shared with httpx's thread pool,
and a 50-200ms Parquet write would compete with HTTP request scheduling
during a hot trading window. We use our own single-worker
`ThreadPoolExecutor` named "recorder-".

Storage layout:
    {output_dir}/date=YYYY-MM-DD/market={ticker}/part-NNNNNN.parquet

Where YYYY-MM-DD is the wall-clock day the recorder saw the tick (UTC).
The market subdirectory uses the literal Kalshi ticker with non-[A-Za-z0-9_.-]
characters replaced by `_` so the path is filesystem-safe on all OSes.

Schema (pyarrow):
    recorded_at_ms : int64    — UTC Unix milliseconds when recorder buffered tick
    conn_id        : string   — which pool connection emitted it
    market_ticker  : string   — Kalshi market_ticker
    sequence       : int64    — Kalshi per-market seq number
    frame_type     : string   — "orderbook_snapshot" | "orderbook_delta" | ...
    yes_bid_cents  : int32    — nullable
    yes_ask_cents  : int32    — nullable
    payload_json   : string   — full original payload, JSON-serialized

Atomic writes: each part file is written first as `part-NNNNNN.parquet.tmp`,
then renamed. Readers that see only `.parquet` files (no `.tmp`) never load
a partial write.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from phantom.kalshi.pool.config import PoolConfig
from phantom.kalshi.pool.frame import AcceptedTick
from phantom.logging import get_logger

log = get_logger(__name__)


SCHEMA = pa.schema([
    ("recorded_at_ms", pa.int64()),
    ("conn_id", pa.string()),
    ("market_ticker", pa.string()),
    ("sequence", pa.int64()),
    ("frame_type", pa.string()),
    ("yes_bid_cents", pa.int32()),
    ("yes_ask_cents", pa.int32()),
    ("payload_json", pa.string()),
])


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.\-]")


def _safe_dir_name(s: str) -> str:
    """Replace filesystem-unsafe characters in a market ticker with underscore."""
    return _SAFE_NAME_RE.sub("_", s) if s else "unknown"


def _wall_clock_ms() -> int:
    """Wall-clock UTC milliseconds. Separate function so tests can patch it."""
    return int(time.time() * 1000)


def _row_from_tick(tick: AcceptedTick, recorded_at_ms: int) -> dict[str, Any]:
    """Project an AcceptedTick into the recorder's flat schema row."""
    msg = tick.payload.get("msg") if isinstance(tick.payload, dict) else None
    msg = msg if isinstance(msg, dict) else {}
    yes_bid_raw = msg.get("yes_bid")
    yes_ask_raw = msg.get("yes_ask")
    try:
        yes_bid = int(yes_bid_raw) if yes_bid_raw is not None else None
    except (TypeError, ValueError):
        yes_bid = None
    try:
        yes_ask = int(yes_ask_raw) if yes_ask_raw is not None else None
    except (TypeError, ValueError):
        yes_ask = None
    frame_type = str(tick.payload.get("type", "")) if isinstance(tick.payload, dict) else ""
    return {
        "recorded_at_ms": recorded_at_ms,
        "conn_id": tick.conn_id,
        "market_ticker": tick.market_ticker,
        "sequence": int(tick.sequence),
        "frame_type": frame_type,
        "yes_bid_cents": yes_bid,
        "yes_ask_cents": yes_ask,
        "payload_json": json.dumps(tick.payload, separators=(",", ":"), sort_keys=True),
    }


@dataclass(slots=True)
class ParquetRecorder:
    """Async consumer that flushes AcceptedTicks to partitioned Parquet."""

    source: asyncio.Queue[AcceptedTick]
    output_dir: Path
    config: PoolConfig
    wall_clock_ms: Callable[[], int] = field(default=_wall_clock_ms)

    _buffer: list[AcceptedTick] = field(default_factory=list, init=False)
    _last_flush_at: float = field(default=0.0, init=False)
    _part_seq: dict[tuple[str, str], int] = field(
        default_factory=lambda: defaultdict(int), init=False,
    )
    _executor: ThreadPoolExecutor = field(init=False)
    _closed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.output_dir = Path(self.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        # Dedicated single-worker pool so flushes serialize and never race
        # on filenames. Architect: don't share with httpx's default pool.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recorder-")
        self._last_flush_at = self.config.clock()

    @property
    def buffered_count(self) -> int:
        return len(self._buffer)

    # ---- public lifecycle ----

    async def run_until_idle(self, max_idle_seconds: float = 5.0) -> int:
        """Drain `source` until it's been empty for `max_idle_seconds`. Returns rows written.

        Useful in tests where we want a deterministic stop after the producer
        finishes. In production, use `run_forever()` and cancel from outside.
        """
        rows_written = 0
        while True:
            try:
                tick = await asyncio.wait_for(self.source.get(), timeout=max_idle_seconds)
            except TimeoutError:
                rows_written += await self._flush()
                return rows_written
            await self._handle_tick(tick)
            rows_written += await self._maybe_flush()

    async def run_forever(self) -> None:
        """Drain `source` forever, flushing on row count or time. Cancel to stop."""
        while True:
            timeout = self._time_until_next_flush()
            try:
                tick = await asyncio.wait_for(self.source.get(), timeout=timeout)
            except TimeoutError:
                await self._flush()
                continue
            await self._handle_tick(tick)
            await self._maybe_flush()

    async def aclose(self) -> None:
        """Final flush + shut down the thread pool. Idempotent."""
        if self._closed:
            return
        await self._flush()
        self._executor.shutdown(wait=True)
        self._closed = True

    async def __aenter__(self) -> ParquetRecorder:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ---- internals ----

    async def _handle_tick(self, tick: AcceptedTick) -> None:
        self._buffer.append(tick)

    async def _maybe_flush(self) -> int:
        """Flush if buffer is full or time threshold exceeded. Returns rows written."""
        if len(self._buffer) >= self.config.recorder_flush_rows:
            return await self._flush()
        elapsed = self.config.clock() - self._last_flush_at
        if elapsed >= self.config.recorder_flush_seconds and self._buffer:
            return await self._flush()
        return 0

    def _time_until_next_flush(self) -> float:
        """Seconds until the time-based flush fires, given current clock."""
        elapsed = self.config.clock() - self._last_flush_at
        remaining = self.config.recorder_flush_seconds - elapsed
        return max(0.05, remaining)

    async def _flush(self) -> int:
        """Drain the current buffer to disk. Returns the number of rows written."""
        if not self._buffer:
            self._last_flush_at = self.config.clock()
            return 0

        # Swap buffer so collection can continue while flush runs in the
        # thread pool. Critical-section: under single-threaded asyncio, the
        # swap is atomic between awaits.
        rows = self._buffer
        self._buffer = []
        self._last_flush_at = self.config.clock()

        # Materialize wall-clock ms once for the whole batch — cheaper than
        # per-tick, and tests can patch one function.
        recorded_at_ms = self.wall_clock_ms()

        # Partition by (date, market_ticker).
        partitions: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        date_str = datetime.now(UTC).strftime("%Y-%m-%d")
        for tick in rows:
            partitions[(date_str, tick.market_ticker)].append(
                _row_from_tick(tick, recorded_at_ms)
            )

        loop = asyncio.get_running_loop()
        total = 0
        for (date, market), part_rows in partitions.items():
            part_seq = self._part_seq[(date, market)]
            self._part_seq[(date, market)] = part_seq + 1
            await loop.run_in_executor(
                self._executor,
                self._write_partition,
                date, market, part_seq, part_rows,
            )
            total += len(part_rows)
        log.debug(
            "recorder_flushed",
            rows=total, partitions=len(partitions), buffered_remaining=len(self._buffer),
        )
        return total

    def _write_partition(
        self, date: str, market: str, part_seq: int, rows: list[dict[str, Any]],
    ) -> None:
        """Synchronous write to disk. Runs in the dedicated thread pool."""
        safe_market = _safe_dir_name(market)
        part_dir = self.output_dir / f"date={date}" / f"market={safe_market}"
        part_dir.mkdir(parents=True, exist_ok=True)
        part_name = f"part-{part_seq:06d}.parquet"
        tmp_path = part_dir / (part_name + ".tmp")
        final_path = part_dir / part_name

        table = pa.Table.from_pylist(rows, schema=SCHEMA)
        pq.write_table(table, tmp_path, compression="snappy")
        tmp_path.replace(final_path)


# -------------------- Sprint 1 backlog: offline compaction --------------------

def compact_partition(part_dir: Path) -> tuple[int, int, int]:
    """Merge `part-*.parquet` files in `part_dir` into a single `compact-*.parquet`.

    Returns `(files_in, files_out, rows_written)`. `files_out` is 0 when
    nothing was compacted (single or zero part files, or a `.tmp` file
    is present indicating the recorder is mid-write).

    Atomicity: writes to `compact-NNNNNN.parquet.tmp` first, then renames.
    Source `part-*.parquet` files are removed only after the rename
    succeeds. If the write fails, the tmp file is cleaned up and the
    source parts stay intact.

    Why offline: keeping compaction out of the recorder's hot path
    avoids contending with live flushes for the dedicated thread pool.
    Operators run `scripts/compact_recorder.py` on demand (cron, manual)
    to consolidate days of accumulated parts into one file per
    partition.

    Subsequent compaction runs append a new `compact-N` file; existing
    `compact-*.parquet` files are left alone (read-only history). A
    future iteration may also coalesce compact-* files when their
    count grows — out of scope for the v1 backlog item.
    """
    log_data = {"part_dir": str(part_dir)}

    if any(part_dir.glob("*.tmp")):
        log.debug("compact_skip_tmp_present", **log_data)
        return (0, 0, 0)

    parts = sorted(part_dir.glob("part-*.parquet"))
    if len(parts) <= 1:
        # Nothing to merge: 0 parts (empty partition) or 1 part (already
        # the minimum). Return the input count for caller telemetry.
        log.debug("compact_skip_insufficient_parts",
                  part_count=len(parts), **log_data)
        return (len(parts), 0, 0)

    # Use ParquetFile(p).read() instead of pq.read_table(p) — the latter
    # uses pyarrow's dataset API, which auto-infers `date` and `market`
    # columns from the hive-partition path and silently widens the
    # schema. ParquetFile.read() returns exactly the columns stored in
    # the file (matching SCHEMA), so the compacted output is shape-
    # compatible with the recorder's own writes.
    tables = [pq.ParquetFile(p).read() for p in parts]
    merged = pa.concat_tables(tables)
    rows = merged.num_rows

    # Next compact-N sequence number — don't overwrite existing compacts.
    existing = sorted(part_dir.glob("compact-*.parquet"))
    next_num = (
        int(existing[-1].stem.split("-")[1]) + 1 if existing else 0
    )

    final_name = f"compact-{next_num:06d}.parquet"
    final_path = part_dir / final_name
    tmp_path = part_dir / (final_name + ".tmp")

    try:
        pq.write_table(merged, tmp_path, compression="snappy")
        tmp_path.replace(final_path)
    except Exception:
        # If write or rename failed, clean up the tmp and re-raise.
        # Sources are still intact so the operator can retry.
        tmp_path.unlink(missing_ok=True)
        raise

    # Remove sources only after the compact file is durable.
    for p in parts:
        p.unlink()

    log.info(
        "compact_partition_done",
        files_in=len(parts), rows=rows, output=str(final_path),
        **log_data,
    )
    return (len(parts), 1, rows)


def compact_recorder_output(root: Path) -> dict[str, int]:
    """Walk `root` for `date=*/market=*/` partitions and compact each.

    Returns a summary dict with totals across all partitions visited.
    Partitions with 0 or 1 part files are counted in `partitions_seen`
    but not in `partitions_compacted`.
    """
    root = Path(root)
    summary = {
        "partitions_seen": 0,
        "partitions_compacted": 0,
        "files_in": 0,
        "files_out": 0,
        "rows_total": 0,
    }
    if not root.is_dir():
        log.warning("compact_root_missing", root=str(root))
        return summary

    for date_dir in sorted(root.glob("date=*")):
        for market_dir in sorted(date_dir.glob("market=*")):
            summary["partitions_seen"] += 1
            files_in, files_out, rows = compact_partition(market_dir)
            if files_out > 0:
                summary["partitions_compacted"] += 1
                summary["files_in"] += files_in
                summary["files_out"] += files_out
                summary["rows_total"] += rows
    log.info("compact_recorder_output_done", **summary, root=str(root))
    return summary
