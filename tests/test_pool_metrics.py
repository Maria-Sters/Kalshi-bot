from __future__ import annotations

import math

import pytest

from phantom.kalshi.pool.conn import ConnectionState
from phantom.kalshi.pool.metrics import record_tick, update_ema

# -------------------- update_ema --------------------

def test_update_ema_first_sample_returns_value() -> None:
    assert update_ema(None, 0.5) == 0.5


def test_update_ema_weights_recent_more_with_default_alpha() -> None:
    out = update_ema(prev=1.0, value=0.0, alpha=0.2)
    assert math.isclose(out, 0.2 * 0.0 + 0.8 * 1.0)


def test_update_ema_alpha_1_replaces_prev() -> None:
    assert update_ema(prev=1.0, value=0.5, alpha=1.0) == 0.5


def test_update_ema_alpha_0_keeps_prev() -> None:
    assert update_ema(prev=1.0, value=0.5, alpha=0.0) == 1.0


# -------------------- record_tick --------------------

def _state(conn_id: str = "c1", started_at: float = 0.0) -> ConnectionState:
    return ConnectionState(conn_id=conn_id, started_at=started_at)


def test_first_tick_sets_last_tick_only() -> None:
    state = _state()
    record_tick(state, now=10.0)
    assert state.last_tick_at == 10.0
    assert state.inter_tick_ema_seconds is None
    assert state.jitter_ema_seconds is None


def test_second_tick_sets_inter_tick_ema_but_not_jitter() -> None:
    """Jitter needs a baseline EMA, so it requires a third sample."""
    state = _state()
    record_tick(state, now=10.0)
    record_tick(state, now=10.5)
    assert state.last_tick_at == 10.5
    assert state.inter_tick_ema_seconds == 0.5
    assert state.jitter_ema_seconds is None


def test_third_tick_populates_both_emas() -> None:
    state = _state()
    record_tick(state, now=10.0)
    record_tick(state, now=10.5)   # interval=0.5, EMA=0.5
    record_tick(state, now=11.0)   # interval=0.5; deviation from prev EMA (0.5) = 0
    assert state.inter_tick_ema_seconds is not None
    assert state.jitter_ema_seconds is not None
    assert state.jitter_ema_seconds == 0.0  # perfectly steady -> zero jitter


def test_jittery_stream_produces_nonzero_jitter() -> None:
    state = _state()
    times = [0.0, 0.1, 0.5, 0.55, 1.5, 1.55]  # alternating fast/slow
    for t in times:
        record_tick(state, now=t)
    assert state.jitter_ema_seconds is not None
    assert state.jitter_ema_seconds > 0.05


def test_record_tick_alpha_parameter_respected() -> None:
    """Higher alpha = more weight on the new sample."""
    state_high = _state()
    state_low = _state()
    for t in [0.0, 1.0, 2.0]:
        record_tick(state_high, now=t, alpha=0.9)
        record_tick(state_low, now=t, alpha=0.1)
    # Both should have inter_tick_ema set, but differ.
    assert state_high.inter_tick_ema_seconds is not None
    assert state_low.inter_tick_ema_seconds is not None
    # With alpha=0.9 vs 0.1, after the third tick the EMAs should differ.
    # Both expect ema=1.0 if steady, but for steady stream they converge.
    # Use an unsteady stream instead:
    state_high2 = _state()
    state_low2 = _state()
    for t in [0.0, 1.0, 2.0, 2.1]:
        record_tick(state_high2, now=t, alpha=0.9)
        record_tick(state_low2, now=t, alpha=0.1)
    # alpha=0.9 reacts faster to the 0.1 interval; ema should be closer to 0.1.
    assert state_high2.inter_tick_ema_seconds < state_low2.inter_tick_ema_seconds


@pytest.mark.parametrize("alpha", [0.0, 0.1, 0.5, 0.9, 1.0])
def test_record_tick_handles_alpha_extremes(alpha: float) -> None:
    state = _state()
    for t in [0.0, 0.5, 1.0, 1.5]:
        record_tick(state, now=t, alpha=alpha)
    # No crashes; EMAs are finite numbers.
    assert state.inter_tick_ema_seconds is not None
    assert state.jitter_ema_seconds is not None
    assert math.isfinite(state.inter_tick_ema_seconds)
    assert math.isfinite(state.jitter_ema_seconds)
