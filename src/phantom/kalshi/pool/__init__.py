"""6-layer hardened WebSocket pool for Kalshi market data.

Layer summary:
- L1 Warmup & Quality Gate     -> filters.warmup_quality_check
- L2 Dynamic Spawning          -> reaper.Reaper.run (Sprint 1 Days 3-4)
- L3 Stale Tick Guard          -> filters.stale_tick_guard (Day 5)
- L4 First-Tick Skip           -> filters.first_tick_skip
- L5 Staggered Startup         -> startup.staggered_startup
- L6 Anti-Jitter Reaper        -> reaper.Reaper.cull (Days 6-7)

See docs/SPRINTS/sprint-1.md for the full architecture.
"""
from phantom.kalshi.pool.config import PoolConfig
from phantom.kalshi.pool.frame import (
    AcceptedTick,
    Frame,
    Rejected,
    RejectionReason,
)

__all__ = [
    "AcceptedTick",
    "Frame",
    "PoolConfig",
    "Rejected",
    "RejectionReason",
]
