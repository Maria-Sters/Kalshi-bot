from __future__ import annotations

import pytest

from phantom.strategy import (
    Action,
    CancelOrder,
    EnterLimit,
    Event,
    Fill,
    NoOp,
    OrderRejected,
    ReplaceOrder,
    Tick,
    WindowClose,
    WindowOpen,
)


def test_event_union_includes_all_concrete_types() -> None:
    """Type-checker contract: Event union should accept any of the five concretes."""
    events: list[Event] = [
        WindowOpen(market_ticker="M", window_open_at=0.0, window_close_at=10.0),
        Tick(market_ticker="M", ts=1.0, sequence=1, yes_bid_cents=50, yes_ask_cents=51),
        Fill(order_id="o", client_order_id="c", market_ticker="M",
             side="yes", price_cents=50, count=1, ts=2.0),
        OrderRejected(client_order_id="c", market_ticker="M",
                      reason="insufficient_balance", raw_message="...", ts=3.0),
        WindowClose(market_ticker="M", closed_at=10.0),
    ]
    assert len(events) == 5


def test_action_union_includes_all_concrete_types() -> None:
    actions: list[Action] = [
        EnterLimit(market_ticker="M", side="yes", price_cents=50, count=1,
                   client_order_id="c1"),
        CancelOrder(order_id="o1"),
        ReplaceOrder(order_id="o1", new_price_cents=55, new_count=1),
        NoOp(reason="test"),
    ]
    assert len(actions) == 4


def test_window_open_is_frozen() -> None:
    w = WindowOpen(market_ticker="M", window_open_at=0.0, window_close_at=10.0)
    with pytest.raises((AttributeError, Exception)):
        w.market_ticker = "other"  # type: ignore[misc]


def test_window_close_default_resolution_is_unresolved() -> None:
    w = WindowClose(market_ticker="M", closed_at=10.0)
    assert w.resolution == "unresolved"


def test_window_close_can_carry_resolution() -> None:
    w = WindowClose(market_ticker="M", closed_at=10.0, resolution="yes")
    assert w.resolution == "yes"


def test_fill_records_partial_count_not_total() -> None:
    """Docstring contract: count is the just-filled amount, not total."""
    f = Fill(
        order_id="o", client_order_id="c", market_ticker="M",
        side="yes", price_cents=50, count=3, ts=1.0,
    )
    assert f.count == 3  # the runner must aggregate across multiple Fills


def test_order_rejected_carries_raw_message() -> None:
    """Strategies may want to inspect raw for unusual error shapes."""
    r = OrderRejected(
        client_order_id="c", market_ticker="M",
        reason="insufficient_balance",
        raw_message='{"error":{"code":"insufficient_balance"}}', ts=1.0,
    )
    assert "insufficient_balance" in r.raw_message


def test_enter_limit_requires_client_order_id() -> None:
    """No default cid — strategies must mint their own for correlation."""
    with pytest.raises(TypeError):
        EnterLimit(market_ticker="M", side="yes", price_cents=50, count=1)  # type: ignore[call-arg]


def test_noop_default_reason_is_empty() -> None:
    n = NoOp()
    assert n.reason == ""


def test_replace_order_independent_from_cancel_order() -> None:
    """Atomic replace shape distinct from cancel; tests dispatch is type-driven."""
    c = CancelOrder(order_id="o1")
    r = ReplaceOrder(order_id="o1", new_price_cents=55, new_count=2)
    assert type(c) is not type(r)
