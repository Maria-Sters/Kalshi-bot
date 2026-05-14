"""ConsensusExternalSource — wraps multiple sources, requires agreement.

Production strategies that depend on external price feeds (Type 1
BTC window-open) should not trust a single venue: if Binance's WS
hiccups, a strategy that only watches Binance silently degrades. Run
Binance + Coinbase through this wrapper; if they disagree by more than
the configured threshold (default 0.5%), `health` flips to STALE and
the strategy can decide to skip the window.

The wrapper exposes the same `ExternalPriceSource` Protocol as a single
source, so strategies don't know they're seeing consensus.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from phantom.signals.external import (
    ExternalPriceSource,
    ExternalSample,
    SourceHealth,
)


@dataclass(frozen=True, slots=True)
class ConsensusReading:
    """A consensus price snapshot with disagreement metadata."""
    price: float                # mean of agreeing sources
    ts: float
    disagreement_bps: int       # max abs bp deviation between sources
    contributing_sources: int   # how many sources contributed


class ConsensusExternalSource:
    """Wraps N sources; consensus = mean if all agree within threshold.

    Health rules:
      - OK if at least `min_healthy_sources` are OK AND
        disagreement_bps <= `max_disagreement_bps`.
      - STALE otherwise (but not DISCONNECTED unless all children are).
      - DISCONNECTED if all children are DISCONNECTED.
    """

    def __init__(
        self,
        children: Sequence[ExternalPriceSource],
        *,
        name: str = "consensus",
        min_healthy_sources: int = 2,
        max_disagreement_bps: int = 50,
    ) -> None:
        if not children:
            raise ValueError("ConsensusExternalSource requires >=1 child")
        if min_healthy_sources < 1:
            raise ValueError(f"min_healthy_sources must be >=1, got {min_healthy_sources}")
        self._children = tuple(children)
        self._name = name
        self._min_healthy = min_healthy_sources
        self._max_disagreement_bps = max_disagreement_bps

    @property
    def name(self) -> str:
        return self._name

    @property
    def children(self) -> tuple[ExternalPriceSource, ...]:
        return self._children

    def latest(self) -> ExternalSample | None:
        reading = self._compute_consensus()
        if reading is None:
            return None
        return ExternalSample(price=reading.price, ts=reading.ts, source_name=self._name)

    def recent(self, since_ms: int) -> tuple[ExternalSample, ...]:
        """Best-effort merge of child histories.

        Returns samples from the freshest child (usually the OK ones).
        Not strict consensus across history — that would require time-
        aligned bucketing which Sprint 2 doesn't need yet.
        """
        merged: list[ExternalSample] = []
        for child in self._children:
            if child.health != SourceHealth.DISCONNECTED:
                merged.extend(child.recent(since_ms))
        merged.sort(key=lambda s: s.ts)
        return tuple(merged)

    @property
    def health(self) -> SourceHealth:
        healths = [c.health for c in self._children]
        if all(h == SourceHealth.DISCONNECTED for h in healths):
            return SourceHealth.DISCONNECTED
        healthy_count = sum(1 for h in healths if h == SourceHealth.OK)
        if healthy_count < self._min_healthy:
            return SourceHealth.STALE
        # Even with enough OK children, disagreement may degrade us.
        reading = self._compute_consensus()
        if reading is None:
            return SourceHealth.STALE
        if reading.disagreement_bps > self._max_disagreement_bps:
            return SourceHealth.STALE
        return SourceHealth.OK

    def consensus_reading(self) -> ConsensusReading | None:
        """Full consensus snapshot including disagreement metadata.

        Returns None if no contributing samples are available. Useful
        when building `MarketView.external` — the runner can call this
        to populate `disagreement_bps` and `healthy` flags.
        """
        return self._compute_consensus()

    def _compute_consensus(self) -> ConsensusReading | None:
        samples: list[ExternalSample] = []
        for child in self._children:
            if child.health == SourceHealth.OK:
                latest = child.latest()
                if latest is not None:
                    samples.append(latest)
        if not samples:
            return None
        prices = [s.price for s in samples]
        mean_price = sum(prices) / len(prices)
        # Disagreement: max absolute deviation from mean, in bps.
        max_dev = max(abs(p - mean_price) for p in prices)
        if mean_price == 0:
            disagreement_bps = 0
        else:
            disagreement_bps = round((max_dev / mean_price) * 10_000)
        # Use the freshest sample's timestamp as the consensus ts.
        latest_ts = max(s.ts for s in samples)
        return ConsensusReading(
            price=mean_price,
            ts=latest_ts,
            disagreement_bps=disagreement_bps,
            contributing_sources=len(samples),
        )
