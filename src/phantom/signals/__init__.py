"""External price signal abstractions.

The strategy never imports `phantom.signals` directly — it receives an
`ExternalSnapshot` via `MarketView.external`. The runner is responsible
for assembling that snapshot from an `ExternalPriceSource`.

This package provides:
  - `ExternalPriceSource` Protocol (the shape every source satisfies)
  - `FakeExternalSource` (test double — scripted samples)
  - `ConsensusExternalSource` (wraps multiple sources, requires agreement)
  - Binance / Coinbase concrete sources (Sprint 2 Day 3)
"""
from phantom.signals.external import (
    ExternalPriceSource,
    ExternalSample,
    FakeExternalSource,
    SourceHealth,
)

__all__ = [
    "ExternalPriceSource",
    "ExternalSample",
    "FakeExternalSource",
    "SourceHealth",
]
