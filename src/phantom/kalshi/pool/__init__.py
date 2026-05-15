"""6-layer hardened WebSocket pool for Kalshi market data.

Layer summary:
- L1 Warmup & Quality Gate     -> filters.evaluate_warmup_gate
- L2 Dynamic Spawning          -> reaper.Reaper.plan_cycle (Days 3-4)
- L3 Stale Tick Guard          -> filters.stale_tick_guard (Day 5)
- L4 First-Tick Skip           -> filters.first_tick_skip
- L5 Staggered Startup         -> startup.staggered_startup
- L6 Anti-Jitter Reaper        -> reaper.Reaper.select_victims (Days 3-4 scaffold; Days 6-7 full)

See docs/SPRINTS/sprint-1.md for the full architecture.
"""
from phantom.kalshi.pool.config import PoolConfig
from phantom.kalshi.pool.conn import ConnectionState, ManagedConnection
from phantom.kalshi.pool.dashboard import render_dashboard, run_dashboard
from phantom.kalshi.pool.dedupe import SeqDedupe
from phantom.kalshi.pool.frame import (
    AcceptedTick,
    Frame,
    Rejected,
    RejectionReason,
)
from phantom.kalshi.pool.pool import Pool, PoolConnectionFactory, PoolMetrics
from phantom.kalshi.pool.reaper import Reaper, ReaperDecision
from phantom.kalshi.pool.recorder import SCHEMA as RECORDER_SCHEMA
from phantom.kalshi.pool.recorder import (
    ParquetRecorder,
    compact_partition,
    compact_recorder_output,
)

__all__ = [
    "RECORDER_SCHEMA",
    "AcceptedTick",
    "ConnectionState",
    "Frame",
    "ManagedConnection",
    "ParquetRecorder",
    "Pool",
    "PoolConfig",
    "PoolConnectionFactory",
    "PoolMetrics",
    "Reaper",
    "ReaperDecision",
    "Rejected",
    "RejectionReason",
    "SeqDedupe",
    "compact_partition",
    "compact_recorder_output",
    "render_dashboard",
    "run_dashboard",
]
