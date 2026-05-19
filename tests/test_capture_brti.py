"""Tests for scripts/capture_brti.py (Sprint 5 Day 8 Task 3 - optional).

Exercises the DuckDB schema + insert path (the bulk of the script's
non-network logic) and the capture loop's interaction with a fake
BRTI client. The live WS path is not unit-tested; that's covered by
scripts/probe_brti.py against the real endpoint.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import duckdb
import pytest

from phantom.sources.brti import BRTITick

# Load the script as a module so its top-level functions are importable.
_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "capture_brti", _HERE / "scripts" / "capture_brti.py",
)
assert _SPEC is not None and _SPEC.loader is not None
capture_brti = importlib.util.module_from_spec(_SPEC)
sys.modules["capture_brti"] = capture_brti
_SPEC.loader.exec_module(capture_brti)


# -------------------- open_db / schema --------------------


def test_open_db_creates_schema(tmp_path: Path) -> None:
    """First open on a fresh path creates the brti_ticks table."""
    db = tmp_path / "brti.duckdb"
    conn = capture_brti.open_db(str(db))
    try:
        # Schema is queryable.
        rows = conn.execute("SELECT COUNT(*) FROM brti_ticks").fetchone()
        assert rows == (0,)
    finally:
        conn.close()


def test_open_db_idempotent(tmp_path: Path) -> None:
    """Re-opening an existing DB with the table doesn't fail or reset data."""
    db = tmp_path / "brti.duckdb"
    conn = capture_brti.open_db(str(db))
    capture_brti.insert_ticks(conn, [BRTITick(time_ms=1, value=10.0, received_at_ms=2)])
    conn.close()

    conn2 = capture_brti.open_db(str(db))
    try:
        rows = conn2.execute("SELECT COUNT(*) FROM brti_ticks").fetchone()
        assert rows == (1,)
    finally:
        conn2.close()


# -------------------- insert_ticks --------------------


def _open_in_mem() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    conn.execute(capture_brti.SCHEMA_SQL)
    return conn


def test_insert_ticks_empty_is_noop() -> None:
    conn = _open_in_mem()
    try:
        assert capture_brti.insert_ticks(conn, []) == 0
        assert conn.execute("SELECT COUNT(*) FROM brti_ticks").fetchone() == (0,)
    finally:
        conn.close()


def test_insert_ticks_round_trip() -> None:
    """A batch of three distinct ticks inserts cleanly + readable back."""
    conn = _open_in_mem()
    try:
        ticks = [
            BRTITick(time_ms=1_000, value=77_100.0, received_at_ms=1_500),
            BRTITick(time_ms=2_000, value=77_150.0, received_at_ms=2_500),
            BRTITick(time_ms=3_000, value=77_200.0, received_at_ms=3_500),
        ]
        inserted = capture_brti.insert_ticks(conn, ticks)
        assert inserted == 3
        rows = conn.execute(
            "SELECT time_ms, value, received_at_ms FROM brti_ticks ORDER BY time_ms"
        ).fetchall()
        assert rows == [
            (1_000, 77_100.0, 1_500),
            (2_000, 77_150.0, 2_500),
            (3_000, 77_200.0, 3_500),
        ]
    finally:
        conn.close()


def test_insert_ticks_dedupes_on_time_ms_pk() -> None:
    """A re-insert of the same time_ms is silently ignored - returns 0 new rows."""
    conn = _open_in_mem()
    try:
        first = [BRTITick(time_ms=1_000, value=77_100.0, received_at_ms=1)]
        assert capture_brti.insert_ticks(conn, first) == 1
        # Re-insert with same time_ms but different value → ignored.
        again = [BRTITick(time_ms=1_000, value=77_999.0, received_at_ms=2)]
        assert capture_brti.insert_ticks(conn, again) == 0
        # Original value preserved (INSERT OR IGNORE - no UPSERT).
        rows = conn.execute("SELECT value FROM brti_ticks").fetchall()
        assert rows == [(77_100.0,)]
    finally:
        conn.close()


def test_insert_ticks_partial_overlap_inserts_new_only() -> None:
    """A batch with some existing + some new time_ms inserts only the new ones."""
    conn = _open_in_mem()
    try:
        existing = [
            BRTITick(time_ms=1_000, value=77_100.0, received_at_ms=1),
            BRTITick(time_ms=2_000, value=77_150.0, received_at_ms=2),
        ]
        capture_brti.insert_ticks(conn, existing)
        # Now a batch containing both existing and 2 new ones.
        mixed = [
            BRTITick(time_ms=2_000, value=77_999.0, received_at_ms=3),  # duplicate
            BRTITick(time_ms=3_000, value=77_200.0, received_at_ms=4),  # new
            BRTITick(time_ms=4_000, value=77_250.0, received_at_ms=5),  # new
        ]
        assert capture_brti.insert_ticks(conn, mixed) == 2
        total = conn.execute("SELECT COUNT(*) FROM brti_ticks").fetchone()[0]
        assert total == 4
    finally:
        conn.close()


# -------------------- capture_loop with fake client --------------------


class _FakeBRTIClient:
    """Async context manager mimicking BRTIClient for tests.

    Yields each item in `ticks` in order. If `then_raise=True`,
    raises RuntimeError after the last tick (simulating a WS close
    mid-stream). With `then_raise=False`, the subscribe iterator
    exhausts naturally and the session ends without an exception.
    """

    def __init__(
        self,
        *,
        ticks: list[BRTITick] | None = None,
        then_raise: bool = False,
    ) -> None:
        self.ticks = ticks or []
        self.then_raise = then_raise

    async def __aenter__(self) -> _FakeBRTIClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def subscribe(self) -> AsyncIterator[BRTITick]:
        for t in self.ticks:
            yield t
        if self.then_raise:
            raise RuntimeError("fake_disconnect")


def _install_fake_client(
    monkeypatch: pytest.MonkeyPatch, *factories: _FakeBRTIClient,
) -> list[_FakeBRTIClient]:
    """Patch capture_brti.BRTIClient to return successive fakes per call.

    Each `async with BRTIClient() as c:` returns the next pre-built
    `_FakeBRTIClient`. After the list is exhausted, a stub that yields
    nothing is returned (so the reconnect loop terminates on deadline).
    """
    factories_iter = iter(factories)

    def _factory(*_args: object, **_kwargs: object) -> _FakeBRTIClient:
        return next(factories_iter, _FakeBRTIClient(ticks=[]))

    monkeypatch.setattr(capture_brti, "BRTIClient", _factory)
    return list(factories)


def test_capture_loop_inserts_received_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy path: one connected session, ticks flushed + counted."""
    db = tmp_path / "brti.duckdb"
    conn = capture_brti.open_db(str(db))
    fake = _FakeBRTIClient(ticks=[
        BRTITick(time_ms=1, value=77_100.0, received_at_ms=10),
        BRTITick(time_ms=2, value=77_110.0, received_at_ms=20),
        BRTITick(time_ms=3, value=77_120.0, received_at_ms=30),
    ])
    _install_fake_client(monkeypatch, fake)
    try:
        counters = asyncio.run(capture_brti.capture_loop(
            conn,
            duration_s=2.0,  # well after the iterator finishes
            batch_size=2,
            reconnect_delay_s=0.01,
        ))
    finally:
        # capture_loop doesn't close the conn — the caller owns it.
        rows = conn.execute(
            "SELECT time_ms, value FROM brti_ticks ORDER BY time_ms"
        ).fetchall()
        conn.close()
    assert rows == [(1, 77_100.0), (2, 77_110.0), (3, 77_120.0)]
    assert counters["received"] == 3
    assert counters["inserted"] == 3


def test_capture_loop_reconnects_on_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A WS close raises RuntimeError; loop reconnects and continues."""
    db = tmp_path / "brti.duckdb"
    conn = capture_brti.open_db(str(db))
    session1 = _FakeBRTIClient(
        ticks=[
            BRTITick(time_ms=1, value=77_100.0, received_at_ms=10),
            BRTITick(time_ms=2, value=77_110.0, received_at_ms=20),
        ],
        then_raise=True,  # WS close after yielding the two ticks
    )
    session2 = _FakeBRTIClient(ticks=[
        BRTITick(time_ms=3, value=77_120.0, received_at_ms=30),
    ])
    _install_fake_client(monkeypatch, session1, session2)
    try:
        counters = asyncio.run(capture_brti.capture_loop(
            conn,
            duration_s=2.0,
            batch_size=10,  # large so partial-buffer flush exercises
            reconnect_delay_s=0.01,
        ))
    finally:
        rows = conn.execute(
            "SELECT time_ms FROM brti_ticks ORDER BY time_ms"
        ).fetchall()
        conn.close()
    # All three ticks across both sessions are persisted.
    assert rows == [(1,), (2,), (3,)]
    assert counters["received"] == 3
    assert counters["inserted"] == 3
    # Exactly one reconnect between session 1 and session 2.
    assert counters["reconnects"] == 1


def test_capture_loop_zero_duration_returns_after_one_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the WS iterator completes naturally (no reconnect needed),
    the loop returns even with duration_s=0 (the loop hits the natural
    end of the subscribe iterator and returns from _run_one_session
    without raising)."""
    db = tmp_path / "brti.duckdb"
    conn = capture_brti.open_db(str(db))
    # Single short session that completes naturally.
    fake = _FakeBRTIClient(ticks=[
        BRTITick(time_ms=10, value=77_100.0, received_at_ms=100),
    ])
    _install_fake_client(monkeypatch, fake)
    try:
        counters = asyncio.run(capture_brti.capture_loop(
            conn,
            duration_s=0.0,  # infinite per docstring, but iterator exhausts
            batch_size=10,
            reconnect_delay_s=0.01,
        ))
    finally:
        conn.close()
    assert counters["received"] == 1
    assert counters["inserted"] == 1


def test_capture_loop_partial_buffer_flushed_on_session_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session ends with fewer ticks than batch_size — the partial buffer
    must be flushed (not lost) when _run_one_session exits."""
    db = tmp_path / "brti.duckdb"
    conn = capture_brti.open_db(str(db))
    fake = _FakeBRTIClient(ticks=[
        BRTITick(time_ms=1, value=77_100.0, received_at_ms=10),
    ])
    _install_fake_client(monkeypatch, fake)
    try:
        counters = asyncio.run(capture_brti.capture_loop(
            conn,
            duration_s=1.0,
            batch_size=100,  # batch never fills; flush only on session end
            reconnect_delay_s=0.01,
        ))
    finally:
        rows = conn.execute("SELECT COUNT(*) FROM brti_ticks").fetchone()
        conn.close()
    assert rows == (1,)
    assert counters["inserted"] == 1
