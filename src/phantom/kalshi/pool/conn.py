from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ConnectionState:
    """Per-connection state used by per-frame filters and the reaper.

    Stays small and serializable so it can be inspected via the dashboard.
    Full ManagedConnection (with the actual WS) lands with L2 in Days 3-4.
    """

    conn_id: str
    started_at: float                  # monotonic seconds when connection opened
    first_tick_seen: bool = False      # L4
    accepted_count: int = 0
    rejected_count: int = 0

    # L6 Anti-Jitter Reaper bookkeeping
    last_tick_at: float | None = None
    inter_tick_ema_seconds: float | None = None  # EMA of inter-arrival intervals
    jitter_ema_seconds: float | None = None      # EMA of |interval - EMA|
