from __future__ import annotations

import pytest

from phantom.kalshi.pool.conn import ConnectionState
from phantom.kalshi.pool.filters import (
    WarmupResult,
    evaluate_warmup_gate,
    first_tick_skip,
)
from phantom.kalshi.pool.frame import Frame, Rejected, RejectionReason
from tests.fixtures.ws_streams import (
    burst_with_jump,
    custom_payload,
    kalshi_orderbook_delta,
    kalshi_orderbook_snapshot,
    kalshi_subscribed_ack,
    non_tick_noise,
    steady_stream,
)

# -------------------- L4 First-Tick Skip --------------------

def _state(conn_id: str = "c1") -> ConnectionState:
    return ConnectionState(conn_id=conn_id, started_at=0.0)


def test_first_tick_skip_drops_first_tick_and_marks_state() -> None:
    state = _state()
    frame = kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X")
    out = first_tick_skip(frame, state)
    assert isinstance(out, Rejected)
    assert out.reason == RejectionReason.FIRST_TICK
    assert state.first_tick_seen is True


def test_first_tick_skip_passes_second_tick() -> None:
    state = _state()
    f1 = kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1)
    f2 = kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=50, yes_ask=51, seq=2)
    first_tick_skip(f1, state)
    out = first_tick_skip(f2, state)
    assert out is f2


def test_first_tick_skip_ignores_non_tick_frames() -> None:
    """Non-tick frames must not consume the first-tick slot."""
    state = _state()
    ack = kalshi_subscribed_ack("c1", 0.0)
    out_ack = first_tick_skip(ack, state)
    assert out_ack is ack
    assert state.first_tick_seen is False

    tick = kalshi_orderbook_snapshot("c1", 0.1, "KXBTC-X")
    out_tick = first_tick_skip(tick, state)
    assert isinstance(out_tick, Rejected)
    assert state.first_tick_seen is True


def test_first_tick_skip_per_connection_state_independent() -> None:
    state_a = _state("c1")
    state_b = _state("c2")
    f_a = kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X")
    f_b = kalshi_orderbook_snapshot("c2", 0.0, "KXBTC-X")
    out_a = first_tick_skip(f_a, state_a)
    out_b = first_tick_skip(f_b, state_b)
    assert isinstance(out_a, Rejected) and isinstance(out_b, Rejected)
    assert state_a.first_tick_seen and state_b.first_tick_seen


def test_first_tick_skip_records_frame_type_in_detail() -> None:
    state = _state()
    frame = kalshi_orderbook_delta("c1", 0.0, "KXBTC-X", yes_bid=50, yes_ask=51, seq=1)
    out = first_tick_skip(frame, state)
    assert isinstance(out, Rejected)
    assert "orderbook_delta" in out.detail


def test_first_tick_skip_unknown_frame_type_does_not_count_as_tick() -> None:
    state = _state()
    weird = custom_payload("c1", 0.0, {"type": "heartbeat"})
    out = first_tick_skip(weird, state)
    assert out is weird
    assert state.first_tick_seen is False


# -------------------- L1 Warmup Quality Gate --------------------

def test_warmup_passes_when_min_ticks_met_and_no_large_jumps() -> None:
    frames = list(
        steady_stream(
            "c1", "KXBTC-X", start_time=0.0, interval_s=1.0, n=5,
            start_mid_cents=50, drift_cents_per_tick=0,
        )
    )
    result = evaluate_warmup_gate(
        frames, ["KXBTC-X"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert isinstance(result, WarmupResult)
    assert result.passed
    assert result.per_market_tick_counts["KXBTC-X"] == 5
    assert result.per_market_max_jump_cents["KXBTC-X"] == 0


def test_warmup_fails_when_too_few_ticks() -> None:
    frames = list(steady_stream("c1", "KXBTC-X", n=2))
    result = evaluate_warmup_gate(
        frames, ["KXBTC-X"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert not result.passed
    assert "only 2 ticks" in result.reason


def test_warmup_fails_when_range_exceeds_limit() -> None:
    """A 20c step partway through the window blows out the max-min range."""
    frames = list(
        burst_with_jump(
            "c1", "KXBTC-X", n=5, base_mid_cents=50, jump_cents=20, jump_at_index=2,
        )
    )
    result = evaluate_warmup_gate(
        frames, ["KXBTC-X"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert not result.passed
    assert "range" in result.reason
    assert result.per_market_max_jump_cents["KXBTC-X"] == 20


def test_warmup_fails_if_any_target_market_missing() -> None:
    """Two markets in target list, only one has frames."""
    frames = list(steady_stream("c1", "KXBTC-A", n=5))
    result = evaluate_warmup_gate(
        frames, ["KXBTC-A", "KXBTC-B"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert not result.passed
    assert "KXBTC-B" in result.reason
    assert result.per_market_tick_counts["KXBTC-B"] == 0


def test_warmup_ignores_frames_for_markets_not_in_target_list() -> None:
    frames = list(steady_stream("c1", "KXBTC-X", n=5)) + list(
        steady_stream("c2", "OTHER-X", n=5)
    )
    result = evaluate_warmup_gate(
        frames, ["KXBTC-X"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert result.passed
    assert "OTHER-X" not in result.per_market_tick_counts


def test_warmup_ignores_non_tick_frames() -> None:
    frames = list(non_tick_noise("c1"))
    result = evaluate_warmup_gate(
        frames, ["KXBTC-X"], min_ticks_per_market=1, max_jump_cents=5,
    )
    assert not result.passed
    assert result.per_market_tick_counts["KXBTC-X"] == 0


def test_warmup_with_no_target_markets_passes_vacuously() -> None:
    result = evaluate_warmup_gate([], [], min_ticks_per_market=3, max_jump_cents=5)
    assert result.passed


def test_warmup_tracks_per_market_independently() -> None:
    """One market has plenty of ticks, another has too few. Result fails."""
    frames = list(steady_stream("c1", "A", n=5)) + list(steady_stream("c2", "B", n=2))
    result = evaluate_warmup_gate(
        frames, ["A", "B"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert not result.passed
    assert result.per_market_tick_counts == {"A": 5, "B": 2}


def test_warmup_jump_uses_mid_price_not_raw_bid_or_ask() -> None:
    """Two frames with stable mid but oscillating spread should show zero jump."""
    frames = [
        kalshi_orderbook_snapshot("c1", 0.0, "M", yes_bid=49, yes_ask=51),   # mid=50
        kalshi_orderbook_delta("c1", 0.1, "M", yes_bid=48, yes_ask=52, seq=2),  # mid=50
        kalshi_orderbook_delta("c1", 0.2, "M", yes_bid=50, yes_ask=50, seq=3),  # mid=50
    ]
    result = evaluate_warmup_gate(
        frames, ["M"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert result.passed
    assert result.per_market_max_jump_cents["M"] == 0


def test_warmup_fails_when_no_mids_observable_even_if_count_met() -> None:
    """A feed that emits tick-shaped frames with no parseable mid is suspect.

    Per the playbook, this is exactly the "stale/broken feed" failure the
    gate exists to catch — ticks arrive but carry no price signal.
    """
    frames = [
        kalshi_orderbook_snapshot("c1", 0.0, "M", yes_bid=None, yes_ask=None),
        kalshi_orderbook_delta("c1", 0.1, "M", yes_bid=None, yes_ask=None, seq=2),
        kalshi_orderbook_delta("c1", 0.2, "M", yes_bid=None, yes_ask=None, seq=3),
    ]
    result = evaluate_warmup_gate(
        frames, ["M"], min_ticks_per_market=3, max_jump_cents=5,
    )
    assert not result.passed
    assert "0 observable mids" in result.reason
    assert result.per_market_tick_counts["M"] == 3
    assert result.per_market_max_jump_cents["M"] == 0


@pytest.mark.parametrize(
    "min_ticks,max_jump,expect_pass",
    [
        (1, 100, True),    # very loose: 5 ticks, no jumps -> pass
        (10, 100, False),  # need 10, got 5 -> fail
        (1, 0, False),     # zero-tolerance and drift_cents_per_tick=2 produces jumps
    ],
)
def test_warmup_parametrized_thresholds(
    min_ticks: int, max_jump: int, expect_pass: bool
) -> None:
    frames = list(
        steady_stream("c1", "M", n=5, drift_cents_per_tick=2 if max_jump == 0 else 0)
    )
    result = evaluate_warmup_gate(
        frames, ["M"], min_ticks_per_market=min_ticks, max_jump_cents=max_jump,
    )
    assert result.passed is expect_pass


# -------------------- Frame helpers --------------------

def test_frame_mid_price_handles_missing_msg() -> None:
    f = Frame(conn_id="c1", received_at=0.0, payload={"type": "orderbook_delta"})
    assert f.is_tick
    assert f.mid_price_cents is None


def test_frame_mid_price_handles_non_int_values() -> None:
    f = Frame(
        conn_id="c1", received_at=0.0,
        payload={"type": "orderbook_delta", "msg": {"yes_bid": "x", "yes_ask": 50}},
    )
    assert f.mid_price_cents is None
