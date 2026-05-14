"""L2 first-unique-wins deduplication across N parallel connections.

When N>1 connections subscribe to the same markets, every market frame is
delivered by every connection (Kalshi broadcasts to all subscribers). The
first connection to deliver any given (ticker, seq) wins; subsequent
duplicates from other connections are silently dropped.

Memory bound: `OrderedDict` with FIFO eviction at `capacity`. FIFO not LRU
because once we've accepted a (ticker, seq), we'll never accept it again —
LRU's move-to-end on hits is pure waste in this hot path.

Per Backend Architect directive: this class has NO awaits. The membership
check + insertion + emit must be synchronous to avoid races where another
coroutine slips in between "is this new?" and "I claimed it."
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field


@dataclass(slots=True)
class SeqDedupe:
    """First-unique-wins dedupe for (market_ticker, seq) keys.

    Args:
        capacity: maximum keys held before FIFO eviction kicks in. Default
            50k accommodates ~1k ticks/sec across 100 connections for 50
            seconds, far longer than any single trading window.
    """
    capacity: int = 50_000
    _seen: OrderedDict[tuple[str, int], None] = field(
        default_factory=OrderedDict, repr=False, init=False
    )
    evicted_count: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise ValueError(f"capacity must be >=1, got {self.capacity}")

    def accept(self, market_ticker: str, seq: int) -> bool:
        """Return True if this is the first time we've seen (ticker, seq).

        Inserts the key on True, evicts the oldest entry if at capacity.
        Returns False on duplicate. No mutation on False.
        """
        key = (market_ticker, seq)
        if key in self._seen:
            return False
        if len(self._seen) >= self.capacity:
            self._seen.popitem(last=False)
            self.evicted_count += 1
        self._seen[key] = None
        return True

    def __contains__(self, key: tuple[str, int]) -> bool:
        return key in self._seen

    def __len__(self) -> int:
        return len(self._seen)

    def clear(self) -> None:
        """Reset state. Call between trading windows if dedupe scope is per-window."""
        self._seen.clear()
        self.evicted_count = 0
