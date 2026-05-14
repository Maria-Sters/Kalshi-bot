from __future__ import annotations

import pytest

from phantom.kalshi.pool.config import PoolConfig


def test_default_config_is_valid() -> None:
    config = PoolConfig()
    assert config.n_connections == 100
    assert config.warmup_lead_seconds >= config.warmup_gate_seconds
    assert 0.0 < config.cull_fraction < 1.0


@pytest.mark.parametrize("bad", [0, -1, -100])
def test_n_connections_must_be_positive(bad: int) -> None:
    with pytest.raises(ValueError, match="n_connections"):
        PoolConfig(n_connections=bad)


@pytest.mark.parametrize("bad", [0.0, 1.0, 1.5, -0.1])
def test_cull_fraction_must_be_open_interval(bad: float) -> None:
    with pytest.raises(ValueError, match="cull_fraction"):
        PoolConfig(cull_fraction=bad)


def test_startup_span_ms_can_be_zero() -> None:
    PoolConfig(startup_span_ms=0)


def test_startup_span_ms_cannot_be_negative() -> None:
    with pytest.raises(ValueError, match="startup_span_ms"):
        PoolConfig(startup_span_ms=-1)


def test_warmup_lead_must_be_at_least_gate_seconds() -> None:
    with pytest.raises(ValueError, match="warmup_lead_seconds"):
        PoolConfig(warmup_lead_seconds=3.0, warmup_gate_seconds=5.0)


def test_per_cycle_respawns_cannot_exceed_per_minute() -> None:
    with pytest.raises(ValueError, match="per-cycle"):
        PoolConfig(max_respawns_per_cycle=30, max_respawns_per_minute=10)


def test_clock_is_callable_and_returns_monotonic_seconds() -> None:
    config = PoolConfig()
    t1 = config.clock()
    t2 = config.clock()
    assert isinstance(t1, float) and isinstance(t2, float)
    assert t2 >= t1


def test_clock_injection_for_tests() -> None:
    """A fake clock can be injected for deterministic time in tests."""
    fake_now = [100.0]

    def fake_clock() -> float:
        return fake_now[0]

    config = PoolConfig(clock=fake_clock)
    assert config.clock() == 100.0
    fake_now[0] = 200.0
    assert config.clock() == 200.0
