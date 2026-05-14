"""L2 + L6 controllers: dynamic spawning and anti-jitter reaping.

The Reaper is a pure-logic class. It looks at the current set of
`ManagedConnection`s, decides who to cull and how many to spawn, and
returns those decisions. The Pool executes them — actually awaiting
`conn.stop()` and starting new ones — so the Reaper itself has no
asyncio code beyond accepting an injected clock.

Two key budgets enforced (architect directive, playbook):
  - max_respawns_per_minute: hard cap on respawn rate over rolling 60s
  - max_respawns_per_cycle:  per 4s cycle, to avoid stampedes

And a grace period:
  - new connections cannot be culled within `jitter_grace_seconds` of
    `started_at`. Without this, the first jittery sample of a young
    connection would always sink it.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from phantom.kalshi.pool.config import PoolConfig
    from phantom.kalshi.pool.conn import ManagedConnection


@dataclass(slots=True)
class ReaperDecision:
    """A single cycle's verdict for the pool to execute."""
    cull_conn_ids: list[str]
    spawn_count: int
    reason: str


class Reaper:
    """Pure-logic spawn/cull controller.

    Lifetime: matches the Pool's lifetime. Tracks rolling respawn history
    for budget enforcement. Stateful only for the rate-limit accounting.
    """

    def __init__(
        self,
        config: PoolConfig,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock or config.clock
        # Timestamps of recent respawns; we trim entries older than 60s
        # on every cycle to bound memory.
        self._respawn_history: deque[float] = deque()

    @property
    def respawns_last_minute(self) -> int:
        now = self._clock()
        self._trim_history(now)
        return len(self._respawn_history)

    def _trim_history(self, now: float) -> None:
        cutoff = now - 60.0
        while self._respawn_history and self._respawn_history[0] < cutoff:
            self._respawn_history.popleft()

    def record_respawn(self, when: float | None = None) -> None:
        """Mark that a respawn happened; counts against the per-minute budget."""
        ts = self._clock() if when is None else when
        self._respawn_history.append(ts)

    def can_respawn(self) -> bool:
        """True iff at least one respawn fits within the per-minute budget."""
        return self.respawns_last_minute < self._config.max_respawns_per_minute

    def select_victims(
        self, connections: dict[str, ManagedConnection]
    ) -> list[str]:
        """Rank live connections by jitter EMA and return the worst N.

        N = ceil(cull_fraction * total_eligible). A connection is eligible
        iff it's older than `jitter_grace_seconds` AND has a jitter EMA set
        (i.e., has produced enough ticks to be measurable). Tie-break by
        inter_tick_ema_seconds (slower = worse) then by conn_id (deterministic).

        Only the connections returned should be culled; the pool decides
        how to respawn replacements.
        """
        now = self._clock()
        grace = self._config.jitter_grace_seconds

        eligible: list[tuple[float, float, str]] = []
        for conn_id, conn in connections.items():
            state = conn.state
            if (now - state.started_at) < grace:
                continue
            if state.jitter_ema_seconds is None:
                continue
            jitter = state.jitter_ema_seconds
            inter = state.inter_tick_ema_seconds or 0.0
            eligible.append((jitter, inter, conn_id))

        if not eligible:
            return []

        # Sort worst-first: highest jitter, then highest inter-tick, then id.
        eligible.sort(key=lambda t: (-t[0], -t[1], t[2]))

        target = max(1, ceil(self._config.cull_fraction * len(eligible)))
        # Cap to per-cycle respawn budget so we don't decide more cull than
        # we can respawn replacements for.
        cap = min(target, self._config.max_respawns_per_cycle)
        return [conn_id for _, _, conn_id in eligible[:cap]]

    def plan_cycle(
        self, connections: dict[str, ManagedConnection]
    ) -> ReaperDecision:
        """Produce a cull+spawn decision for this 4s cycle.

        Honors the per-minute budget: if we're already at the limit, no
        culls this cycle (since each cull needs a respawn).
        """
        if not self.can_respawn():
            return ReaperDecision(
                cull_conn_ids=[],
                spawn_count=0,
                reason=f"per-minute budget exhausted ({self.respawns_last_minute})",
            )

        victims = self.select_victims(connections)
        if not victims:
            return ReaperDecision(
                cull_conn_ids=[], spawn_count=0, reason="no eligible victims",
            )

        # Cap victim count by remaining per-minute budget.
        remaining_minute = (
            self._config.max_respawns_per_minute - self.respawns_last_minute
        )
        capped = victims[:remaining_minute]
        return ReaperDecision(
            cull_conn_ids=capped,
            spawn_count=len(capped),
            reason=f"culling {len(capped)} of {len(victims)} eligible",
        )
