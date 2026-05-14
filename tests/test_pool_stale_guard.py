from __future__ import annotations

import pytest

from phantom.kalshi.pool.filters import stale_tick_guard
from phantom.kalshi.pool.frame import Frame, Rejected, RejectionReason
from tests.fixtures.ws_streams import (
    custom_payload,
    kalshi_orderbook_delta,
    kalshi_orderbook_snapshot,
    kalshi_subscribed_ack,
)


def _tick(mid: int, ticker: str = "M") -> Frame:
    return kalshi_orderbook_delta(
        "c1", 0.0, ticker, yes_bid=mid, yes_ask=mid + 1, seq=1,
    )


def test_within_tolerance_passes() -> None:
    frame = _tick(mid=52)
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=5)
    assert out is frame


def test_at_exactly_max_delta_passes() -> None:
    """Inclusive bound: delta == max_delta is accepted, not rejected."""
    frame = _tick(mid=55)
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=5)
    assert out is frame


def test_above_baseline_by_more_than_max_rejects() -> None:
    frame = _tick(mid=66)
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=15)
    assert isinstance(out, Rejected)
    assert out.reason == RejectionReason.STALE
    assert "delta=16c" in out.detail


def test_below_baseline_by_more_than_max_rejects() -> None:
    """Symmetric rejection — below baseline matters as much as above."""
    frame = _tick(mid=20)
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=15)
    assert isinstance(out, Rejected)
    assert "delta=30c" in out.detail


def test_non_tick_frame_passes_through() -> None:
    ack = kalshi_subscribed_ack("c1", 0.0)
    out = stale_tick_guard(ack, baseline_cents=50, max_delta_cents=5)
    assert out is ack


def test_frame_with_no_observable_mid_passes() -> None:
    """If we can't compute mid, we can't evaluate staleness — pass."""
    frame = kalshi_orderbook_delta("c1", 0.0, "M", yes_bid=None, yes_ask=None, seq=1)
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=5)
    assert out is frame


def test_unknown_frame_type_passes() -> None:
    weird = custom_payload("c1", 0.0, {"type": "heartbeat"})
    out = stale_tick_guard(weird, baseline_cents=50, max_delta_cents=5)
    assert out is weird


@pytest.mark.parametrize(
    "mid,baseline,max_delta,expect_pass",
    [
        (50, 50, 0, True),     # exact match, zero tolerance
        (51, 50, 0, False),    # zero-tolerance rejects any change
        (49, 50, 0, False),    # zero-tolerance, symmetric
        (49, 50, 1, True),     # within bound
        (50, 50, 15, True),    # well within bound
        (100, 50, 15, False),  # way off
        (0, 50, 15, False),    # zero is far below
    ],
)
def test_stale_tick_guard_parametrized(
    mid: int, baseline: int, max_delta: int, expect_pass: bool,
) -> None:
    frame = _tick(mid=mid)
    out = stale_tick_guard(frame, baseline_cents=baseline, max_delta_cents=max_delta)
    if expect_pass:
        assert out is frame
    else:
        assert isinstance(out, Rejected)


def test_detail_includes_useful_diagnostics() -> None:
    frame = _tick(mid=90)
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=10)
    assert isinstance(out, Rejected)
    assert "delta=40c" in out.detail
    assert "baseline=50c" in out.detail
    assert "max=10c" in out.detail


def test_snapshot_frame_evaluated_like_delta() -> None:
    """Both snapshot and delta frames should be subject to L3."""
    snapshot = kalshi_orderbook_snapshot(
        "c1", 0.0, "M", yes_bid=99, yes_ask=99, seq=1,
    )
    out = stale_tick_guard(snapshot, baseline_cents=50, max_delta_cents=10)
    assert isinstance(out, Rejected)


def test_rejected_record_preserves_conn_id_and_received_at() -> None:
    frame = kalshi_orderbook_delta(
        "conn-XYZ", 12345.6, "M", yes_bid=99, yes_ask=99, seq=1,
    )
    out = stale_tick_guard(frame, baseline_cents=50, max_delta_cents=5)
    assert isinstance(out, Rejected)
    assert out.conn_id == "conn-XYZ"
    assert out.received_at == 12345.6
