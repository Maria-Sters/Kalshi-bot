"""End-to-end integration tests for Pool with FakeWS connections.

Each test spawns 1-3 connections, pushes scripted frames through, drains
the output queue, and verifies the expected accepts/rejects/dedupe behavior.
No real network, no real clock dependence — fully deterministic.
"""
from __future__ import annotations

import asyncio

import pytest

from phantom.kalshi.pool import (
    AcceptedTick,
    Pool,
    PoolConfig,
    RejectionReason,
)
from tests.fixtures.fake_ws import FakeWS


def _orderbook_frames(
    ticker: str, count: int, *, base_seq: int = 1, mid: int = 50,
) -> list[dict]:
    """Produce a snapshot followed by deltas."""
    out: list[dict] = []
    for i in range(count):
        out.append({
            "type": "orderbook_delta" if i > 0 else "orderbook_snapshot",
            "msg": {
                "market_ticker": ticker, "seq": base_seq + i,
                "yes_bid": mid, "yes_ask": mid + 1,
            },
        })
    return out


def _factory_for(frames_per_conn: dict[str, list[dict]]):
    """Returns a PoolConnectionFactory that looks up scripted frames by conn_id."""
    def make(conn_id: str):
        scripted = frames_per_conn.get(conn_id, [])
        return lambda: FakeWS(list(scripted))
    return make


async def _drain_output(pool: Pool, max_frames: int, timeout: float = 1.0) -> list[AcceptedTick]:
    """Drain up to `max_frames` AcceptedTicks from the output queue."""
    received: list[AcceptedTick] = []
    try:
        async with asyncio.timeout(timeout):
            while len(received) < max_frames:
                tick = await pool.output.get()
                received.append(tick)
    except TimeoutError:
        pass
    return received


async def test_single_connection_emits_accepted_ticks_after_first_skip() -> None:
    """One connection, 5 frames; expect 4 accepted (1 dropped by L4)."""
    frames = _orderbook_frames("KXBTC-X", 5)
    pool = Pool(
        config=PoolConfig(),
        markets=["KXBTC-X"],
        connection_factory=_factory_for({"conn-0": frames}),
    )
    conn = pool.new_connection()
    conn.start(pool.raw_frames)

    # Run the drain in a background task.
    drain_task = asyncio.create_task(pool.drain_forever(), name="drain")
    try:
        ticks = await _drain_output(pool, max_frames=4, timeout=2.0)
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await pool.stop_all_connections()

    assert len(ticks) == 4
    assert all(t.market_ticker == "KXBTC-X" for t in ticks)
    assert [t.sequence for t in ticks] == [2, 3, 4, 5]


async def test_two_connections_dedupe_first_wins() -> None:
    """Two connections subscribe to the same market; each tick accepted at most once."""
    same_frames = _orderbook_frames("M", 4)
    pool = Pool(
        config=PoolConfig(),
        markets=["M"],
        connection_factory=_factory_for({"conn-0": same_frames, "conn-1": same_frames}),
    )
    c0 = pool.new_connection()
    c1 = pool.new_connection()
    c0.start(pool.raw_frames)
    c1.start(pool.raw_frames)

    drain_task = asyncio.create_task(pool.drain_forever(), name="drain")
    try:
        # Each connection emits 4 frames; L4 drops first per-conn -> 3 each remain.
        # Dedupe: only 3 unique (seq 2,3,4) should pass.
        ticks = await _drain_output(pool, max_frames=3, timeout=2.0)
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await pool.stop_all_connections()

    seqs = sorted(t.sequence for t in ticks)
    assert seqs == [2, 3, 4]
    # Dedupe rejected three (one per conn after both have seen each seq).
    assert pool.metrics.rejected_by_reason[RejectionReason.DUPLICATE] >= 3


async def test_l3_baseline_rejects_stale_ticks_end_to_end() -> None:
    """Pool with baseline=50 and max_delta=5 rejects mids far from 50."""
    def _f(kind: str, seq: int, bid: int, ask: int) -> dict:
        return {
            "type": kind,
            "msg": {"market_ticker": "M", "seq": seq, "yes_bid": bid, "yes_ask": ask},
        }
    frames = [
        _f("orderbook_snapshot", 1, 50, 51),  # L4-dropped
        _f("orderbook_delta", 2, 50, 51),     # mid 50 — accepted
        _f("orderbook_delta", 3, 90, 91),     # 90c jump — L3 rejects
        _f("orderbook_delta", 4, 52, 53),     # back to stable — accepted
    ]
    config = PoolConfig(stale_max_delta_cents=5)
    pool = Pool(
        config=config, markets=["M"],
        connection_factory=_factory_for({"conn-0": frames}),
    )
    pool.set_baselines({"M": 50})
    conn = pool.new_connection()
    conn.start(pool.raw_frames)

    drain_task = asyncio.create_task(pool.drain_forever(), name="drain")
    try:
        ticks = await _drain_output(pool, max_frames=2, timeout=2.0)
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await pool.stop_all_connections()

    seqs = sorted(t.sequence for t in ticks)
    assert seqs == [2, 4]
    assert pool.metrics.rejected_by_reason[RejectionReason.STALE] == 1


async def test_pool_metrics_snapshot_consistent_after_run() -> None:
    pool = Pool(
        config=PoolConfig(),
        markets=["M"],
        connection_factory=_factory_for({"conn-0": _orderbook_frames("M", 3)}),
    )
    conn = pool.new_connection()
    conn.start(pool.raw_frames)

    drain_task = asyncio.create_task(pool.drain_forever(), name="drain")
    try:
        await _drain_output(pool, max_frames=2, timeout=2.0)
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await pool.stop_all_connections()

    m = pool.metrics
    assert m.accepted == 2
    assert m.rejected_by_reason[RejectionReason.FIRST_TICK] == 1
    assert m.dedupe_size == 2


async def test_run_reaper_cycle_returns_decision_without_executing() -> None:
    """run_reaper_cycle is purely informational; execute_decision is separate."""
    pool = Pool(
        config=PoolConfig(),
        markets=["M"],
        connection_factory=_factory_for({}),
    )
    # No connections registered -> no eligible victims -> empty decision.
    decision = pool.run_reaper_cycle()
    assert decision.cull_conn_ids == []
    assert decision.spawn_count == 0


@pytest.mark.parametrize("n_dupes", [1, 5, 20])
async def test_dedupe_handles_many_duplicates(n_dupes: int) -> None:
    """Multiple connections all forwarding identical seqs — only the first per seq accepted."""
    frames = _orderbook_frames("M", 3)
    factory_map = {f"conn-{i}": frames for i in range(n_dupes)}
    pool = Pool(
        config=PoolConfig(),
        markets=["M"],
        connection_factory=_factory_for(factory_map),
    )
    for _ in range(n_dupes):
        c = pool.new_connection()
        c.start(pool.raw_frames)

    drain_task = asyncio.create_task(pool.drain_forever(), name="drain")
    try:
        # Each conn emits 3 frames; L4 drops 1 (snapshot) per conn.
        # Of the remaining 2*n_dupes frames, only 2 are unique (seq 2,3).
        ticks = await _drain_output(pool, max_frames=2, timeout=3.0)
    finally:
        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)
        await pool.stop_all_connections()

    assert sorted(t.sequence for t in ticks) == [2, 3]
    expected_dupes = max(0, (n_dupes - 1) * 2)
    assert pool.metrics.rejected_by_reason[RejectionReason.DUPLICATE] >= expected_dupes
