from __future__ import annotations

from phantom.signals import (
    ExternalSample,
    FakeExternalSource,
    SourceHealth,
)


def _sample(price: float = 100.0, ts: float = 0.0, name: str = "fake") -> ExternalSample:
    return ExternalSample(price=price, ts=ts, source_name=name)


def test_fake_source_initially_empty() -> None:
    src = FakeExternalSource()
    assert src.latest() is None
    assert src.recent(since_ms=0) == ()


def test_fake_source_latest_after_feed() -> None:
    src = FakeExternalSource()
    src.feed(_sample(price=99.0, ts=1.0))
    src.feed(_sample(price=100.0, ts=2.0))
    latest = src.latest()
    assert latest is not None
    assert latest.price == 100.0


def test_fake_source_recent_filters_by_since_ms() -> None:
    src = FakeExternalSource()
    src.feed(_sample(ts=1.0))
    src.feed(_sample(ts=2.0))
    src.feed(_sample(ts=3.0))
    result = src.recent(since_ms=2000)
    assert [s.ts for s in result] == [2.0, 3.0]


def test_fake_source_capacity_bounds_buffer() -> None:
    src = FakeExternalSource(capacity=3)
    for i in range(10):
        src.feed(_sample(ts=float(i)))
    # Only last 3 should remain.
    result = src.recent(since_ms=0)
    assert len(result) == 3
    assert [s.ts for s in result] == [7.0, 8.0, 9.0]


def test_fake_source_default_health_ok() -> None:
    src = FakeExternalSource()
    assert src.health == SourceHealth.OK


def test_fake_source_initial_health_override() -> None:
    src = FakeExternalSource(initial_health=SourceHealth.STALE)
    assert src.health == SourceHealth.STALE


def test_fake_source_set_health() -> None:
    src = FakeExternalSource()
    src.set_health(SourceHealth.DISCONNECTED)
    assert src.health == SourceHealth.DISCONNECTED


def test_fake_source_feed_many() -> None:
    src = FakeExternalSource()
    src.feed_many([_sample(ts=1.0), _sample(ts=2.0), _sample(ts=3.0)])
    assert len(src.recent(since_ms=0)) == 3


def test_fake_source_clear() -> None:
    src = FakeExternalSource()
    src.feed(_sample(ts=1.0))
    src.clear()
    assert src.latest() is None
    assert src.recent(since_ms=0) == ()


def test_fake_source_name_default_and_custom() -> None:
    assert FakeExternalSource().name == "fake"
    assert FakeExternalSource(name="binance").name == "binance"


def test_external_sample_is_frozen() -> None:
    s = _sample()
    try:
        s.price = 999.0  # type: ignore[misc]
    except (AttributeError, Exception):
        return
    raise AssertionError("ExternalSample should be immutable")


def test_source_health_values() -> None:
    """StrEnum values used by clients (e.g. dashboard, logs) — locked down."""
    assert SourceHealth.OK == "ok"
    assert SourceHealth.STALE == "stale"
    assert SourceHealth.DISCONNECTED == "disconnected"
