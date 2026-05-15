"""Pool orchestrator — composes all six layers into one running system.

Design summary:
- Connections push raw `Frame` objects into a shared queue (`raw_frames`).
- The drain loop pulls each frame, runs it through L4 → L3 → L2 dedupe,
  and emits surviving `AcceptedTick`s to the output queue.
- A separate reaper loop wakes every `spawn_cycle_seconds`, asks Reaper
  what to cull/spawn, and executes the decision.
- L1 warmup is invoked explicitly by the caller before `run_forever()`
  starts the drain loop; baselines populate `self._baselines`.

Why the filter chain lives in a synchronous `_classify` method rather than
a per-filter async middleware: architect directive (no awaits in the
accept-emit critical path). The async wrappers (`drain_one_frame`,
`run_forever`) only `await` on queue I/O.

Testability is the priority. Every state transition is invokable from a
test without spinning up the full asyncio event loop:
  - `pool.add_connection(conn)` / `pool.new_connection(...)`
  - `pool._classify(frame)`      — pure decision, no queue effects
  - `pool.drain_one_frame()`     — one queue → output cycle
  - `pool.run_reaper_cycle()`    — synchronous decision
  - `pool.execute_decision(...)` — async cull + spawn

The full `run_forever()` ties these together for production.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from phantom.kalshi.pool.config import PoolConfig
from phantom.kalshi.pool.conn import ConnectionFactory, ManagedConnection
from phantom.kalshi.pool.dedupe import SeqDedupe
from phantom.kalshi.pool.filters import first_tick_skip, stale_tick_guard
from phantom.kalshi.pool.frame import (
    AcceptedTick,
    Frame,
    Rejected,
    RejectionReason,
)
from phantom.kalshi.pool.reaper import Reaper, ReaperDecision
from phantom.kalshi.pool.startup import staggered_startup
from phantom.logging import get_logger

if TYPE_CHECKING:
    pass

log = get_logger(__name__)


# Factory-of-factories: given a fresh conn_id, return the WS factory for that
# connection. In production: lambda cid: lambda: KalshiWS(url, signer).
# In tests: lambda cid: lambda: FakeWS(scripted_frames_for_cid).
PoolConnectionFactory = Callable[[str], ConnectionFactory]


@dataclass(frozen=True, slots=True)
class PoolMetrics:
    """A snapshot of pool counters at a point in time."""
    accepted: int
    rejected_by_reason: dict[RejectionReason, int]
    live_connections: int
    dedupe_size: int
    dedupe_evictions: int


@dataclass(slots=True)
class Pool:
    """The 6-layer hardened WebSocket pool, composed."""

    config: PoolConfig
    markets: list[str]
    connection_factory: PoolConnectionFactory

    _connections: dict[str, ManagedConnection] = field(default_factory=dict, init=False)
    _raw_frames: asyncio.Queue[Frame] = field(init=False)
    _output: asyncio.Queue[AcceptedTick] = field(init=False)
    _dedupe: SeqDedupe = field(init=False)
    _reaper: Reaper = field(init=False)
    _baselines: dict[str, int] = field(default_factory=dict, init=False)
    _rejection_counts: Counter[RejectionReason] = field(default_factory=Counter, init=False)
    _accepted_count: int = field(default=0, init=False)
    _next_conn_id: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self._raw_frames = asyncio.Queue(maxsize=10_000)
        self._output = asyncio.Queue()
        self._dedupe = SeqDedupe(capacity=self.config.dedupe_capacity)
        self._reaper = Reaper(self.config, clock=self.config.clock)
        # Pre-seed counters so dict(metrics.rejected_by_reason) always has
        # every key, even before any rejection of that kind has happened.
        for reason in RejectionReason:
            self._rejection_counts[reason] = 0

    # ---- properties ----

    @property
    def output(self) -> asyncio.Queue[AcceptedTick]:
        """Consumer-facing queue of accepted ticks."""
        return self._output

    @property
    def raw_frames(self) -> asyncio.Queue[Frame]:
        """Internal queue connections write into. Exposed for tests."""
        return self._raw_frames

    @property
    def connections(self) -> Mapping[str, ManagedConnection]:
        """Read-only view of currently registered connections."""
        return self._connections

    @property
    def baselines(self) -> Mapping[str, int]:
        return self._baselines

    @property
    def metrics(self) -> PoolMetrics:
        return PoolMetrics(
            accepted=self._accepted_count,
            rejected_by_reason=dict(self._rejection_counts),
            live_connections=sum(1 for c in self._connections.values() if c.is_running),
            dedupe_size=len(self._dedupe),
            dedupe_evictions=self._dedupe.evicted_count,
        )

    # ---- configuration / state-setting ----

    def set_baselines(self, baselines: Mapping[str, int]) -> None:
        """Set per-market mid-price baselines (typically from L1 warmup).

        Markets without a baseline skip L3 entirely — useful when bootstrapping
        or for markets the operator has explicitly disabled the gate on.
        """
        self._baselines = dict(baselines)

    # ---- connection lifecycle ----

    def add_connection(self, conn: ManagedConnection) -> None:
        """Register a pre-built connection. Does NOT start its task."""
        if conn.conn_id in self._connections:
            raise ValueError(f"connection {conn.conn_id} already registered")
        self._connections[conn.conn_id] = conn

    def remove_connection(self, conn_id: str) -> ManagedConnection | None:
        return self._connections.pop(conn_id, None)

    def new_connection(self) -> ManagedConnection:
        """Mint a fresh connection using the configured factory and register it.

        Caller is responsible for `conn.start(pool.raw_frames)` to kick off
        the recv loop.
        """
        conn_id = f"conn-{self._next_conn_id}"
        self._next_conn_id += 1
        factory = self.connection_factory(conn_id)
        conn = ManagedConnection(
            conn_id, self.markets, factory, clock=self.config.clock,
        )
        self.add_connection(conn)
        return conn

    # ---- the filter chain ----

    def _classify(self, frame: Frame) -> AcceptedTick | Rejected | None:
        """Apply L4 → L3 → L2 dedupe synchronously.

        Returns:
            AcceptedTick — frame survived all filters; caller emits.
            Rejected — frame was filtered out; reason recorded.
            None — frame was non-tick or otherwise silently skipped.

        Side effects: updates per-connection state (first_tick_seen,
        accepted/rejected counts) and the pool's rejection counters.
        """
        conn = self._connections.get(frame.conn_id)
        if conn is None:
            # Frame arrived from a connection we don't know about (culled, or
            # injected by tests directly). Silently drop — no counter update.
            return None

        # L4 First-Tick Skip
        out = first_tick_skip(frame, conn.state)
        if isinstance(out, Rejected):
            self._record_rejection(out)
            return out

        if not out.is_tick:
            # Non-tick frames (subscribe acks, pings) are not failures.
            return None

        # L3 Stale Tick Guard (only if we have a baseline for this market)
        market = out.market_ticker
        if market and market in self._baselines:
            guard_out = stale_tick_guard(
                out, self._baselines[market],
                max_delta_cents=self.config.stale_max_delta_cents,
            )
            if isinstance(guard_out, Rejected):
                self._record_rejection(guard_out)
                return guard_out
            out = guard_out

        # L2 Dedupe (first-unique-wins).
        seq = out.sequence
        if market is None or seq is None:
            return None  # cannot dedupe without (ticker, seq); silent drop

        if not self._dedupe.accept(market, seq):
            self._rejection_counts[RejectionReason.DUPLICATE] += 1
            conn.state.rejected_count += 1
            return Rejected(
                conn_id=out.conn_id,
                received_at=out.received_at,
                reason=RejectionReason.DUPLICATE,
                detail=f"({market}, {seq})",
            )

        # Accept.
        accepted = AcceptedTick(
            conn_id=out.conn_id,
            received_at=out.received_at,
            market_ticker=market,
            sequence=seq,
            payload=out.payload,
            received_at_ms=out.received_at_ms,  # propagate wall-clock from Frame
        )
        self._accepted_count += 1
        conn.state.accepted_count += 1
        return accepted

    def _record_rejection(self, rej: Rejected) -> None:
        self._rejection_counts[rej.reason] += 1
        conn = self._connections.get(rej.conn_id)
        if conn is not None:
            conn.state.rejected_count += 1

    # ---- frame drain ----

    async def drain_one_frame(self) -> AcceptedTick | None:
        """Pull one frame, classify, emit to `output` if accepted.

        Returns the AcceptedTick emitted, or None if the frame was rejected
        or silently dropped. Blocks if `raw_frames` is empty.
        """
        frame = await self._raw_frames.get()
        result = self._classify(frame)
        if isinstance(result, AcceptedTick):
            await self._output.put(result)
            return result
        return None

    async def drain_forever(self) -> None:
        """Drain `raw_frames` indefinitely. Cancel to stop."""
        while True:
            await self.drain_one_frame()

    # ---- reaper integration ----

    def run_reaper_cycle(self) -> ReaperDecision:
        """Synchronously decide what to cull and how many to spawn."""
        return self._reaper.plan_cycle(self._connections)

    async def execute_decision(self, decision: ReaperDecision) -> None:
        """Cull the connections named in the decision, spawn replacements.

        New connections are minted via `self.connection_factory` and their
        recv loops started; they push into `self.raw_frames` like the others.
        """
        for conn_id in decision.cull_conn_ids:
            conn = self.remove_connection(conn_id)
            if conn is not None:
                await conn.stop()
                self._reaper.record_respawn()
                log.info("conn_culled", conn_id=conn_id)

        for _ in range(decision.spawn_count):
            conn = self.new_connection()
            conn.start(self._raw_frames)
            log.info("conn_spawned", conn_id=conn.conn_id)

    async def reaper_forever(self) -> None:
        """Run the reaper cycle on the configured cadence. Cancel to stop."""
        while True:
            await asyncio.sleep(self.config.spawn_cycle_seconds)
            decision = self.run_reaper_cycle()
            if decision.cull_conn_ids:
                log.info(
                    "reaper_decision",
                    cull=decision.cull_conn_ids,
                    spawn=decision.spawn_count,
                    reason=decision.reason,
                )
                await self.execute_decision(decision)

    # ---- end-to-end orchestration ----

    async def run_forever(self) -> None:
        """Spawn N connections, drain frames, run reaper. Cancel to stop.

        Concurrency model:
          - `asyncio.TaskGroup` (Python 3.11+) supervises all child tasks.
          - Each ManagedConnection's recv loop is its own task inside the
            group. If a connection's task raises, only that task's exception
            propagates — others continue.
          - The drain and reaper loops are also tasks in the group.

        On cancel: TaskGroup cancels all children; each connection's
        `_run` unwinds cleanly via its `async with factory()` exit.
        """
        async def _spawn_one(i: int) -> None:
            conn = self.new_connection()
            conn.start(self._raw_frames)

        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.drain_forever(), name="pool-drain")
            tg.create_task(self.reaper_forever(), name="pool-reaper")
            await staggered_startup(
                self.config.n_connections,
                self.config.startup_span_ms / 1000.0,
                _spawn_one,
            )

    async def stop_all_connections(self) -> None:
        """Stop every registered connection. Useful for test teardown."""
        for conn in list(self._connections.values()):
            await conn.stop()
