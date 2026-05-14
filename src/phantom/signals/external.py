"""External price source Protocol + Fake implementation.

Concrete network-attached sources (Binance, Coinbase) ship Sprint 2 Day
3. Today's deliverable is the abstraction every source satisfies plus a
fully scripted test double.

Health lives on the source itself: only the source knows when its own
WebSocket last produced a sample. Composite sources (e.g.
`ConsensusExternalSource`) inspect children's health to compute their
own.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class SourceHealth(StrEnum):
    """Three states for an external price source.

    OK            — receiving fresh samples within the staleness window.
    STALE         — connected but no sample in `max_age_seconds`.
    DISCONNECTED  — the underlying WS or HTTP loop has stopped.
    """
    OK = "ok"
    STALE = "stale"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True, slots=True)
class ExternalSample:
    """A single observation from an external price source."""
    price: float            # USD
    ts: float               # logical seconds
    source_name: str


class ExternalPriceSource(Protocol):
    """The contract a price source satisfies.

    Implementations expose:
      - `name`: short identifier ("binance", "coinbase", "consensus", "fake").
      - `latest()`: most recent sample, or None if never received.
      - `recent(since_ms)`: bounded history of samples newer than the cutoff.
      - `health`: current SourceHealth state.
    """

    @property
    def name(self) -> str: ...

    def latest(self) -> ExternalSample | None: ...

    def recent(self, since_ms: int) -> tuple[ExternalSample, ...]: ...

    @property
    def health(self) -> SourceHealth: ...


class FakeExternalSource:
    """Scripted price source for unit tests.

    Push samples via `feed(sample)` or `feed_many(samples)`. Force a
    health state via `set_health()` — useful for testing strategy
    behavior when feeds degrade.
    """

    def __init__(
        self,
        name: str = "fake",
        *,
        capacity: int = 1024,
        initial_health: SourceHealth = SourceHealth.OK,
    ) -> None:
        self._name = name
        self._samples: deque[ExternalSample] = deque(maxlen=capacity)
        self._health = initial_health

    @property
    def name(self) -> str:
        return self._name

    def latest(self) -> ExternalSample | None:
        if not self._samples:
            return None
        return self._samples[-1]

    def recent(self, since_ms: int) -> tuple[ExternalSample, ...]:
        cutoff = since_ms / 1000.0
        return tuple(s for s in self._samples if s.ts >= cutoff)

    @property
    def health(self) -> SourceHealth:
        return self._health

    # ---- test-only mutators ----

    def feed(self, sample: ExternalSample) -> None:
        """Append one sample to the buffer."""
        self._samples.append(sample)

    def feed_many(self, samples: Iterable[ExternalSample]) -> None:
        for s in samples:
            self.feed(s)

    def set_health(self, health: SourceHealth) -> None:
        self._health = health

    def clear(self) -> None:
        self._samples.clear()
