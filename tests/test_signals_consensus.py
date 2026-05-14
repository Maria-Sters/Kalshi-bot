from __future__ import annotations

import pytest

from phantom.signals import (
    ExternalSample,
    FakeExternalSource,
    SourceHealth,
)
from phantom.signals.consensus import ConsensusExternalSource


def _src(name: str, *, price: float | None, ts: float = 1.0,
         health: SourceHealth = SourceHealth.OK) -> FakeExternalSource:
    src = FakeExternalSource(name=name, initial_health=health)
    if price is not None:
        src.feed(ExternalSample(price=price, ts=ts, source_name=name))
    return src


def test_requires_at_least_one_child() -> None:
    with pytest.raises(ValueError, match=">=1 child"):
        ConsensusExternalSource(children=[])


def test_min_healthy_sources_must_be_positive() -> None:
    with pytest.raises(ValueError, match="min_healthy_sources"):
        ConsensusExternalSource(children=[_src("a", price=100.0)], min_healthy_sources=0)


def test_consensus_returns_mean_when_sources_agree() -> None:
    cs = ConsensusExternalSource(
        children=[_src("a", price=100.0), _src("b", price=100.5)],
        min_healthy_sources=2, max_disagreement_bps=100,
    )
    latest = cs.latest()
    assert latest is not None
    assert abs(latest.price - 100.25) < 1e-9


def test_consensus_health_ok_when_within_threshold() -> None:
    cs = ConsensusExternalSource(
        children=[_src("a", price=100.0), _src("b", price=100.1)],
        min_healthy_sources=2, max_disagreement_bps=100,
    )
    assert cs.health == SourceHealth.OK


def test_consensus_health_stale_when_disagreement_exceeds_threshold() -> None:
    """Binance says 100, Coinbase says 105 — that's ~500bps; default threshold 50bps."""
    cs = ConsensusExternalSource(
        children=[_src("a", price=100.0), _src("b", price=105.0)],
        min_healthy_sources=2, max_disagreement_bps=50,
    )
    assert cs.health == SourceHealth.STALE


def test_consensus_health_stale_when_too_few_healthy_children() -> None:
    cs = ConsensusExternalSource(
        children=[
            _src("a", price=100.0, health=SourceHealth.OK),
            _src("b", price=100.0, health=SourceHealth.STALE),
        ],
        min_healthy_sources=2,
    )
    assert cs.health == SourceHealth.STALE


def test_consensus_health_disconnected_only_if_all_children_disconnected() -> None:
    cs = ConsensusExternalSource(
        children=[
            _src("a", price=None, health=SourceHealth.DISCONNECTED),
            _src("b", price=None, health=SourceHealth.DISCONNECTED),
        ],
        min_healthy_sources=1,
    )
    assert cs.health == SourceHealth.DISCONNECTED


def test_consensus_reading_carries_disagreement_bps() -> None:
    cs = ConsensusExternalSource(
        children=[_src("a", price=100.0), _src("b", price=100.5)],
    )
    reading = cs.consensus_reading()
    assert reading is not None
    # Max abs dev from mean 100.25 is 0.25, / 100.25 ~ 25bps.
    assert 24 <= reading.disagreement_bps <= 26


def test_consensus_reading_none_when_no_healthy_samples() -> None:
    cs = ConsensusExternalSource(
        children=[_src("a", price=None, health=SourceHealth.DISCONNECTED)],
        min_healthy_sources=1,
    )
    assert cs.consensus_reading() is None


def test_consensus_reading_counts_contributing_sources() -> None:
    cs = ConsensusExternalSource(
        children=[
            _src("a", price=100.0),
            _src("b", price=100.5),
            _src("c", price=None, health=SourceHealth.DISCONNECTED),
        ],
        min_healthy_sources=2, max_disagreement_bps=100,
    )
    reading = cs.consensus_reading()
    assert reading is not None
    assert reading.contributing_sources == 2  # 'c' excluded


def test_consensus_recent_merges_child_histories_in_time_order() -> None:
    a = FakeExternalSource(name="a")
    b = FakeExternalSource(name="b")
    a.feed(ExternalSample(price=100.0, ts=1.0, source_name="a"))
    b.feed(ExternalSample(price=101.0, ts=2.0, source_name="b"))
    a.feed(ExternalSample(price=99.0, ts=3.0, source_name="a"))
    cs = ConsensusExternalSource(children=[a, b], min_healthy_sources=2)
    merged = cs.recent(since_ms=0)
    assert [s.ts for s in merged] == [1.0, 2.0, 3.0]


def test_consensus_exposes_children() -> None:
    children = [_src("a", price=100.0), _src("b", price=100.0)]
    cs = ConsensusExternalSource(children=children)
    assert len(cs.children) == 2


def test_consensus_name_default_and_custom() -> None:
    children = [_src("a", price=100.0)]
    assert ConsensusExternalSource(children=children).name == "consensus"
    assert ConsensusExternalSource(children=children, name="btc-cons").name == "btc-cons"
