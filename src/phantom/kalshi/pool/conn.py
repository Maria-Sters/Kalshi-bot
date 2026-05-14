"""Per-connection state and the ManagedConnection lifecycle wrapper.

`ConnectionState` is a pure dataclass — no I/O, no asyncio. Carried with
the connection through its lifetime; reset on respawn.

`ManagedConnection` owns the WS + state and runs a recv loop that emits
`Frame` instances into a caller-provided queue. It does NOT apply filters
or dedupe — that's the pool's job after it dequeues the frame.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(slots=True)
class ConnectionState:
    """Per-connection state used by per-frame filters and the reaper.

    Stays small and serializable so it can be inspected via the dashboard.
    Reset whenever a connection is killed and respawned (architect directive:
    "Culled replicas lose their tracking state").
    """

    conn_id: str
    started_at: float                  # monotonic seconds when connection opened
    first_tick_seen: bool = False      # L4

    # accept/reject counts driven by the pool (not by the connection itself)
    accepted_count: int = 0
    rejected_count: int = 0

    # L6 Anti-Jitter Reaper bookkeeping
    last_tick_at: float | None = None
    inter_tick_ema_seconds: float | None = None  # EMA of inter-arrival intervals
    jitter_ema_seconds: float | None = None      # EMA of |interval - EMA|


class WSLike(Protocol):
    """The subset of KalshiWS that ManagedConnection depends on.

    A `FakeWS` test double can implement this without inheriting.
    """

    async def __aenter__(self) -> WSLike: ...
    async def __aexit__(self, *exc: object) -> None: ...
    async def subscribe(self, channel: str, market_tickers: list[str]) -> int: ...
    def messages(self) -> Any: ...  # AsyncIterator[dict[str, Any]]


# A factory takes no args and returns an entered-or-enterable WS-like object.
# Production: lambda: KalshiWS(ws_url, signer).
# Tests: lambda: FakeWS(scripted_frames).
ConnectionFactory = Callable[[], AbstractAsyncContextManager[WSLike]]


class ManagedConnection:
    """A single Kalshi WS connection managed by the pool.

    Owns:
      - a WS connection (via injectable factory)
      - per-connection state (jitter EMA, last-tick, first-tick-seen)
      - a recv loop that emits Frames into an output queue

    Does NOT:
      - apply filters (L3/L4) — pool drains the queue and does that
      - dedupe — pool uses SeqDedupe on accepted frames
      - decide when to die — reaper does that

    Lifecycle:
      - `start(queue)` creates the asyncio.Task that runs `_run`.
      - Cancel via `stop()` from the pool.
      - On exit (clean or exceptional), the WS context manager closes.
    """

    __slots__ = (
        "_channel", "_clock", "_factory", "_output", "_task",
        "conn_id", "markets", "state",
    )

    def __init__(
        self,
        conn_id: str,
        markets: list[str],
        factory: ConnectionFactory,
        *,
        channel: str = "orderbook_delta",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.conn_id = conn_id
        self.markets = list(markets)
        self._factory = factory
        self._channel = channel
        self._clock = clock or time.monotonic
        self.state = ConnectionState(conn_id=conn_id, started_at=self._clock())
        self._output: asyncio.Queue[Any] | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, output: asyncio.Queue[Any]) -> asyncio.Task[None]:
        """Spawn the recv loop as an asyncio.Task. Returns the task."""
        if self._task is not None and not self._task.done():
            raise RuntimeError(f"connection {self.conn_id} already running")
        self._output = output
        self._task = asyncio.create_task(self._run(), name=f"conn-{self.conn_id}")
        return self._task

    async def stop(self) -> None:
        """Cancel the recv loop and wait for it to unwind cleanly."""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass
        self._task = None

    async def _run(self) -> None:
        """Recv loop. Emits Frames into the output queue until cancelled."""
        from phantom.kalshi.pool.frame import Frame
        from phantom.kalshi.pool.metrics import record_tick

        assert self._output is not None
        async with self._factory() as ws:
            await ws.subscribe(self._channel, self.markets)
            async for payload in ws.messages():
                now = self._clock()
                frame = Frame(conn_id=self.conn_id, received_at=now, payload=payload)
                if frame.is_tick:
                    record_tick(self.state, now)
                await self._output.put(frame)
