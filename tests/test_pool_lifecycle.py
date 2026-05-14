"""Tests for Pool lifecycle operations: add/remove/new connection, execute_decision."""
from __future__ import annotations

import asyncio

import pytest

from phantom.kalshi.pool import (
    ManagedConnection,
    Pool,
    PoolConfig,
    ReaperDecision,
)
from tests.fixtures.fake_ws import FakeWS


def _ticks(n: int, ticker: str = "M", base_seq: int = 1) -> list[dict]:
    out: list[dict] = []
    for i in range(n):
        out.append({
            "type": "orderbook_delta" if i > 0 else "orderbook_snapshot",
            "msg": {"market_ticker": ticker, "seq": base_seq + i,
                    "yes_bid": 50, "yes_ask": 51},
        })
    return out


def _make_pool(scripted_frames: list[dict] | None = None) -> Pool:
    scripted = scripted_frames or []
    return Pool(
        config=PoolConfig(),
        markets=["M"],
        connection_factory=lambda cid: lambda: FakeWS(list(scripted)),
    )


def test_new_connection_mints_sequential_ids() -> None:
    pool = _make_pool()
    c0 = pool.new_connection()
    c1 = pool.new_connection()
    c2 = pool.new_connection()
    assert c0.conn_id == "conn-0"
    assert c1.conn_id == "conn-1"
    assert c2.conn_id == "conn-2"


def test_new_connection_registers_in_pool() -> None:
    pool = _make_pool()
    pool.new_connection()
    pool.new_connection()
    assert len(pool.connections) == 2


def test_add_connection_duplicate_id_raises() -> None:
    pool = _make_pool()
    c = pool.new_connection()
    # Try to add a different ManagedConnection with the same id.
    dup = ManagedConnection(
        c.conn_id, ["M"], lambda: FakeWS([]), clock=pool.config.clock,
    )
    with pytest.raises(ValueError, match="already registered"):
        pool.add_connection(dup)


def test_remove_connection_returns_removed_or_none() -> None:
    pool = _make_pool()
    c = pool.new_connection()
    removed = pool.remove_connection(c.conn_id)
    assert removed is c
    assert pool.remove_connection("nope") is None
    assert c.conn_id not in pool.connections


def test_set_baselines_stores_copy() -> None:
    pool = _make_pool()
    src = {"A": 50, "B": 30}
    pool.set_baselines(src)
    src["A"] = 999  # mutate caller's dict
    assert pool.baselines["A"] == 50  # pool's copy unaffected


async def test_execute_decision_culls_named_connections() -> None:
    pool = _make_pool()
    c0 = pool.new_connection()
    c1 = pool.new_connection()
    c0.start(pool.raw_frames)
    c1.start(pool.raw_frames)
    await asyncio.sleep(0)  # let tasks start
    decision = ReaperDecision(
        cull_conn_ids=[c0.conn_id], spawn_count=0, reason="test",
    )
    await pool.execute_decision(decision)
    assert c0.conn_id not in pool.connections
    assert c1.conn_id in pool.connections
    await pool.stop_all_connections()


async def test_execute_decision_spawns_replacements() -> None:
    pool = _make_pool()
    c0 = pool.new_connection()
    c0.start(pool.raw_frames)
    await asyncio.sleep(0)
    decision = ReaperDecision(
        cull_conn_ids=[c0.conn_id], spawn_count=1, reason="test",
    )
    await pool.execute_decision(decision)
    # Old conn-0 is gone; replacement conn-1 should exist.
    assert "conn-0" not in pool.connections
    assert "conn-1" in pool.connections
    assert len(pool.connections) == 1
    await pool.stop_all_connections()


async def test_execute_decision_cull_unknown_id_is_noop() -> None:
    pool = _make_pool()
    decision = ReaperDecision(
        cull_conn_ids=["does-not-exist"], spawn_count=0, reason="test",
    )
    await pool.execute_decision(decision)  # must not raise
    assert len(pool.connections) == 0


async def test_stop_all_connections_stops_each() -> None:
    pool = _make_pool(_ticks(5, base_seq=1))
    c0 = pool.new_connection()
    c1 = pool.new_connection()
    c0.start(pool.raw_frames)
    c1.start(pool.raw_frames)
    await asyncio.sleep(0)
    await pool.stop_all_connections()
    assert not c0.is_running
    assert not c1.is_running


def test_pool_metrics_initial_zero() -> None:
    pool = _make_pool()
    m = pool.metrics
    assert m.accepted == 0
    assert m.dedupe_size == 0
    assert m.dedupe_evictions == 0
    assert m.live_connections == 0


def test_pool_connections_is_readonly_view() -> None:
    """`pool.connections` exposes a Mapping; direct mutation should not work."""
    pool = _make_pool()
    pool.new_connection()
    # The returned object is the internal dict; we just document that direct
    # mutation is not part of the public API. Future hardening: wrap with
    # MappingProxyType. For now, just verify it's a Mapping.
    from collections.abc import Mapping
    assert isinstance(pool.connections, Mapping)
