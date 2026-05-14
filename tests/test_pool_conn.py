from __future__ import annotations

import asyncio

import pytest

from phantom.kalshi.pool.conn import ManagedConnection
from phantom.kalshi.pool.frame import Frame
from tests.fixtures.fake_ws import factory


def _ticks(n: int, ticker: str = "KXBTC-X") -> list[dict]:
    out: list[dict] = []
    for i in range(n):
        out.append({
            "type": "orderbook_delta" if i > 0 else "orderbook_snapshot",
            "msg": {"market_ticker": ticker, "seq": i + 1,
                    "yes_bid": 50, "yes_ask": 51},
        })
    return out


async def test_managed_connection_starts_subscribes_and_emits_frames() -> None:
    fake = factory(_ticks(3))
    conn = ManagedConnection("c1", markets=["KXBTC-X"], factory=fake)
    output: asyncio.Queue = asyncio.Queue()
    task = conn.start(output)
    await asyncio.wait_for(task, timeout=2.0)

    frames = []
    while not output.empty():
        frames.append(output.get_nowait())
    assert len(frames) == 3
    assert all(isinstance(f, Frame) for f in frames)
    assert all(f.conn_id == "c1" for f in frames)


async def test_managed_connection_updates_jitter_ema_on_ticks() -> None:
    clock_v = [0.0]
    def fake_clock() -> float:
        return clock_v[0]

    fake = factory(_ticks(4))
    conn = ManagedConnection(
        "c2", markets=["KXBTC-X"], factory=fake, clock=fake_clock,
    )

    output: asyncio.Queue = asyncio.Queue()
    task = conn.start(output)
    # Advance the virtual clock between awaits — easiest by manually pumping.
    # Since FakeWS yields immediately we just let the task run; record_tick uses
    # the clock at frame-receive time, all 4 will share now=0.0 -> intervals=0.
    await asyncio.wait_for(task, timeout=2.0)
    assert conn.state.last_tick_at == 0.0
    assert conn.state.inter_tick_ema_seconds == 0.0  # zero interval, steady
    assert conn.state.jitter_ema_seconds == 0.0


async def test_managed_connection_is_running_lifecycle() -> None:
    fake = factory(_ticks(0))  # empty stream — task completes immediately
    conn = ManagedConnection("c3", markets=["X"], factory=fake)
    assert not conn.is_running
    output: asyncio.Queue = asyncio.Queue()
    task = conn.start(output)
    await asyncio.wait_for(task, timeout=2.0)
    assert not conn.is_running  # task done


async def test_managed_connection_double_start_raises() -> None:
    # Use a slow stream so the task is still running when we try to re-start.
    fake = factory(_ticks(3), delays=[10.0, 10.0, 10.0])
    conn = ManagedConnection("c4", markets=["X"], factory=fake)
    output: asyncio.Queue = asyncio.Queue()
    conn.start(output)
    with pytest.raises(RuntimeError, match="already running"):
        conn.start(output)
    await conn.stop()


async def test_managed_connection_stop_cancels_running_task() -> None:
    # Use long delays so messages() blocks; stop() must cancel cleanly.
    fake = factory(_ticks(5), delays=[10.0, 10.0, 10.0, 10.0, 10.0])
    conn = ManagedConnection("c5", markets=["X"], factory=fake)
    output: asyncio.Queue = asyncio.Queue()
    conn.start(output)
    await asyncio.sleep(0.01)  # let the task get into messages()
    await conn.stop()
    assert not conn.is_running


async def test_managed_connection_records_subscription() -> None:
    """The factory's FakeWS records what channels/tickers it subscribed to."""
    fake_instance_holder: list = []

    def factory_with_capture():
        from tests.fixtures.fake_ws import FakeWS
        ws = FakeWS(_ticks(1))
        fake_instance_holder.append(ws)
        return ws

    conn = ManagedConnection("c6", markets=["KXBTC-X", "KXBTC-Y"], factory=factory_with_capture)
    output: asyncio.Queue = asyncio.Queue()
    task = conn.start(output)
    await asyncio.wait_for(task, timeout=2.0)

    assert len(fake_instance_holder) == 1
    ws = fake_instance_holder[0]
    assert ws.entered
    assert ws.exited
    assert ws.subscribed_channels == [("orderbook_delta", ("KXBTC-X", "KXBTC-Y"))]


async def test_managed_connection_initial_state() -> None:
    fake = factory(_ticks(0))
    conn = ManagedConnection("c7", markets=["X"], factory=fake)
    assert conn.state.conn_id == "c7"
    assert conn.state.first_tick_seen is False
    assert conn.state.accepted_count == 0
    assert conn.state.last_tick_at is None
    assert conn.state.inter_tick_ema_seconds is None
    assert conn.state.jitter_ema_seconds is None
