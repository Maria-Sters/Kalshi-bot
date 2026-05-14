from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class PoolConfig:
    """Configuration for the 6-layer Kalshi WebSocket pool.

    All numeric thresholds match the project owner's Polymarket playbook unless
    explicitly noted. See `docs/BUILD_PLAN.md` §5 Phase 1 for the rationale.
    """

    # L2 Dynamic Spawning
    n_connections: int = 100
    spawn_cycle_seconds: float = 4.0
    cull_fraction: float = 0.10                  # bottom 10% each cycle

    # L5 Staggered Startup
    startup_span_ms: int = 1000                  # spread N spawns over 1s

    # L1 Warmup & Quality Gate
    warmup_lead_seconds: float = 15.0            # connect 15s before window
    warmup_gate_seconds: float = 5.0             # evaluate last 5s of warmup
    warmup_min_ticks_per_market: int = 3
    warmup_max_tick_jump_cents: int = 5

    # L3 Stale Tick Guard
    stale_max_delta_cents: int = 15

    # L6 Anti-Jitter Reaper
    jitter_grace_seconds: float = 8.0            # new conn protected for 8s
    max_respawns_per_minute: int = 20
    max_respawns_per_cycle: int = 2

    # Deduplication
    dedupe_capacity: int = 50_000                # FIFO eviction beyond this

    # Recorder
    recorder_flush_rows: int = 10_000
    recorder_flush_seconds: float = 30.0

    # Test-friendly injection points (default = real time)
    clock: Callable[[], float] = field(default=time.monotonic)

    def __post_init__(self) -> None:
        if self.n_connections < 1:
            raise ValueError(f"n_connections must be >=1, got {self.n_connections}")
        if not 0.0 < self.cull_fraction < 1.0:
            raise ValueError(f"cull_fraction must be in (0,1), got {self.cull_fraction}")
        if self.startup_span_ms < 0:
            raise ValueError(f"startup_span_ms must be >=0, got {self.startup_span_ms}")
        if self.warmup_lead_seconds < self.warmup_gate_seconds:
            raise ValueError("warmup_lead_seconds must be >= warmup_gate_seconds")
        if self.max_respawns_per_cycle > self.max_respawns_per_minute:
            raise ValueError("per-cycle respawns must be <= per-minute respawns")
