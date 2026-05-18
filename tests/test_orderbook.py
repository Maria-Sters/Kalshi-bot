"""Tests for the orderbook reconstructor (Sprint 5 Step C foundation).

Covers:
  - OrderbookSide.apply_delta (add, increment, decrement to zero, removal)
  - Orderbook accessors (yes_bid, no_bid, yes_ask, no_ask, yes_mid)
  - Orderbook.apply_snapshot (replace book state)
  - Orderbook.apply_delta_msg (parse + apply one frame's msg block)
  - crossed_arb_cents semantics
  - replay_events end-to-end (snapshot then deltas, snapshot mid-stream)
"""
from __future__ import annotations

import pytest

from phantom.backtest.orderbook import (
    Orderbook,
    OrderbookSide,
    _price_to_cents,
    replay_events,
)

# -------------------- _price_to_cents --------------------


def test_price_to_cents_standard() -> None:
    assert _price_to_cents("0.4400") == 44
    assert _price_to_cents("0.0100") == 1
    assert _price_to_cents("1.0000") == 100


def test_price_to_cents_handles_float_input() -> None:
    assert _price_to_cents(0.44) == 44
    assert _price_to_cents(0.99) == 99


def test_price_to_cents_sub_cent_rounds() -> None:
    # 0.0050 → 0.5 cents → rounds to 0 (Python banker's rounding)
    assert _price_to_cents("0.0050") == 0
    # 0.0051 → 0.51 cents → rounds to 1
    assert _price_to_cents("0.0051") == 1


def test_price_to_cents_returns_none_on_garbage() -> None:
    assert _price_to_cents("not a price") is None
    assert _price_to_cents(None) is None
    assert _price_to_cents("-0.5") is None  # negative
    assert _price_to_cents("2.0") is None    # > $1


# -------------------- OrderbookSide --------------------


def test_side_apply_delta_add_creates_level() -> None:
    s = OrderbookSide()
    s.apply_delta(50, 100.0)
    assert s.levels == {50: 100.0}


def test_side_apply_delta_increment_accumulates() -> None:
    s = OrderbookSide()
    s.apply_delta(50, 100.0)
    s.apply_delta(50, 50.0)
    assert s.levels == {50: 150.0}


def test_side_apply_delta_decrement_to_zero_removes() -> None:
    s = OrderbookSide()
    s.apply_delta(50, 100.0)
    s.apply_delta(50, -100.0)
    assert s.levels == {}


def test_side_apply_delta_decrement_partial_keeps_level() -> None:
    s = OrderbookSide()
    s.apply_delta(50, 100.0)
    s.apply_delta(50, -30.0)
    assert s.levels == {50: 70.0}


def test_side_apply_delta_overshoot_negative_removes() -> None:
    """Decreasing past zero shouldn't leave a negative-qty level."""
    s = OrderbookSide()
    s.apply_delta(50, 10.0)
    s.apply_delta(50, -50.0)  # overshoot
    assert s.levels == {}


def test_side_best_price_empty_returns_none() -> None:
    s = OrderbookSide()
    assert s.best_price() is None


def test_side_best_price_returns_highest() -> None:
    s = OrderbookSide()
    s.apply_delta(50, 100.0)
    s.apply_delta(60, 50.0)
    s.apply_delta(40, 200.0)
    assert s.best_price() == 60


def test_side_total_quantity() -> None:
    s = OrderbookSide()
    s.apply_delta(50, 100.0)
    s.apply_delta(60, 50.0)
    assert s.total_quantity() == 150.0


def test_side_n_levels() -> None:
    s = OrderbookSide()
    assert s.n_levels() == 0
    s.apply_delta(50, 100.0)
    s.apply_delta(60, 50.0)
    assert s.n_levels() == 2


# -------------------- Orderbook accessors --------------------


def test_book_empty_returns_none_for_all_accessors() -> None:
    b = Orderbook()
    assert b.yes_bid is None
    assert b.no_bid is None
    assert b.yes_ask is None
    assert b.no_ask is None
    assert b.yes_mid is None
    assert b.crossed_arb_cents is None
    assert b.is_crossed() is False


def test_book_yes_ask_is_complement_of_no_bid() -> None:
    """yes_ask = 100 - no_bid (selling YES = buying NO)."""
    b = Orderbook()
    b.no_side.apply_delta(35, 100.0)  # someone bidding 35c for NO
    assert b.no_bid == 35
    assert b.yes_ask == 65


def test_book_no_ask_is_complement_of_yes_bid() -> None:
    b = Orderbook()
    b.yes_side.apply_delta(55, 100.0)  # someone bidding 55c for YES
    assert b.yes_bid == 55
    assert b.no_ask == 45


def test_book_yes_mid_when_both_sides_present() -> None:
    """yes_mid = (yes_bid + yes_ask) / 2 = (yes_bid + 100 - no_bid) / 2."""
    b = Orderbook()
    b.yes_side.apply_delta(55, 100.0)  # yes_bid = 55
    b.no_side.apply_delta(40, 100.0)   # no_bid = 40 → yes_ask = 60
    assert b.yes_mid == 57.5


def test_book_yes_mid_none_when_one_side_missing() -> None:
    b = Orderbook()
    b.yes_side.apply_delta(55, 100.0)
    assert b.yes_mid is None  # no NO side -> no yes_ask -> no mid


# -------------------- crossed_arb_cents --------------------


def test_crossed_arb_normal_market_is_negative() -> None:
    """Normal market: yes_bid + no_bid < 100; spread is non-zero."""
    b = Orderbook()
    b.yes_side.apply_delta(50, 100.0)
    b.no_side.apply_delta(45, 100.0)  # 50 + 45 = 95
    assert b.crossed_arb_cents == -5
    assert b.is_crossed() is False


def test_crossed_arb_at_100_is_zero() -> None:
    """yes_bid + no_bid == 100: zero-spread perfect book, not crossed."""
    b = Orderbook()
    b.yes_side.apply_delta(50, 100.0)
    b.no_side.apply_delta(50, 100.0)
    assert b.crossed_arb_cents == 0
    assert b.is_crossed() is False  # strict > 100


def test_crossed_arb_above_100_is_crossed() -> None:
    """yes_bid + no_bid > 100: guaranteed arb."""
    b = Orderbook()
    b.yes_side.apply_delta(55, 100.0)
    b.no_side.apply_delta(50, 100.0)
    assert b.crossed_arb_cents == 5
    assert b.is_crossed() is True


# -------------------- apply_snapshot --------------------


def test_apply_snapshot_replaces_state() -> None:
    b = Orderbook()
    # Pre-populate, then snapshot should wipe.
    b.yes_side.apply_delta(50, 100.0)
    b.no_side.apply_delta(40, 100.0)

    snapshot_msg = {
        "yes_dollars_fp": [["0.6000", "200.0"], ["0.5500", "150.0"]],
        "no_dollars_fp": [["0.3500", "300.0"]],
    }
    b.apply_snapshot(snapshot_msg)
    assert b.yes_side.levels == {60: 200.0, 55: 150.0}
    assert b.no_side.levels == {35: 300.0}
    assert b.yes_bid == 60
    assert b.no_bid == 35


def test_apply_snapshot_handles_missing_sides() -> None:
    b = Orderbook()
    snapshot_msg = {"yes_dollars_fp": [["0.6000", "100.0"]]}
    b.apply_snapshot(snapshot_msg)
    assert b.yes_bid == 60
    assert b.no_bid is None


def test_apply_snapshot_skips_malformed_levels() -> None:
    b = Orderbook()
    snapshot_msg = {
        "yes_dollars_fp": [
            ["0.6000", "100.0"],     # ok
            ["bad_price", "50.0"],   # bad price
            ["0.5000", "not_qty"],   # bad qty
            "not a list",            # not even a list
            ["0.4000"],              # too short
            ["0.3000", "-50.0"],     # negative qty, skip
            ["0.2000", "0"],         # zero qty, skip
        ],
    }
    b.apply_snapshot(snapshot_msg)
    assert b.yes_side.levels == {60: 100.0}


# -------------------- apply_delta_msg --------------------


def test_apply_delta_msg_yes_side() -> None:
    b = Orderbook()
    ok = b.apply_delta_msg({
        "side": "yes",
        "price_dollars": "0.4400",
        "delta_fp": "100.0",
    })
    assert ok is True
    assert b.yes_side.levels == {44: 100.0}


def test_apply_delta_msg_no_side() -> None:
    b = Orderbook()
    ok = b.apply_delta_msg({
        "side": "no",
        "price_dollars": "0.3500",
        "delta_fp": "200.0",
    })
    assert ok is True
    assert b.no_side.levels == {35: 200.0}


def test_apply_delta_msg_negative_decrements() -> None:
    b = Orderbook()
    b.apply_delta_msg({"side": "yes", "price_dollars": "0.4400", "delta_fp": "100.0"})
    b.apply_delta_msg({"side": "yes", "price_dollars": "0.4400", "delta_fp": "-40.0"})
    assert b.yes_side.levels == {44: 60.0}


@pytest.mark.parametrize("bad_msg", [
    {"side": "unknown", "price_dollars": "0.44", "delta_fp": "100.0"},
    {"side": "yes", "price_dollars": "bad", "delta_fp": "100.0"},
    {"side": "yes", "price_dollars": "0.44", "delta_fp": "not_a_number"},
    {"side": "yes", "price_dollars": "0.44"},  # missing delta_fp
    {"price_dollars": "0.44", "delta_fp": "100.0"},  # missing side
])
def test_apply_delta_msg_malformed_returns_false(bad_msg: dict) -> None:
    b = Orderbook()
    assert b.apply_delta_msg(bad_msg) is False
    assert b.yes_side.levels == {}
    assert b.no_side.levels == {}


# -------------------- replay_events --------------------


def test_replay_events_empty_stream() -> None:
    snapshots = list(replay_events([]))
    assert snapshots == []


def test_replay_events_snapshot_then_deltas() -> None:
    """Realistic stream: snapshot establishes book, deltas mutate."""
    events = [
        (
            1000, 1, "orderbook_snapshot",
            {"msg": {
                "yes_dollars_fp": [["0.5000", "100.0"]],
                "no_dollars_fp":  [["0.4500", "100.0"]],
            }},
        ),
        (
            1100, 2, "orderbook_delta",
            {"msg": {"side": "yes", "price_dollars": "0.5500",
                     "delta_fp": "50.0"}},
        ),
        (
            1200, 3, "orderbook_delta",
            {"msg": {"side": "yes", "price_dollars": "0.5000",
                     "delta_fp": "-100.0"}},
        ),
    ]
    snaps = list(replay_events(events))
    assert len(snaps) == 3

    # After snapshot: yes_bid=50, no_bid=45
    assert snaps[0].yes_bid == 50
    assert snaps[0].no_bid == 45
    assert snaps[0].crossed_arb_cents == -5

    # After delta #1: yes adds 55c level → yes_bid=55
    assert snaps[1].yes_bid == 55

    # After delta #2: yes 50c level removed → yes_bid still 55
    assert snaps[2].yes_bid == 55
    assert snaps[2].yes_levels == 1


def test_replay_events_skips_non_orderbook_frames() -> None:
    """`subscribed` ack and other non-tick types pass through unchanged."""
    events = [
        (1000, 1, "subscribed", {"msg": {}}),
        (1100, 2, "orderbook_snapshot",
         {"msg": {"yes_dollars_fp": [["0.5000", "100.0"]]}}),
    ]
    snaps = list(replay_events(events))
    # Only the snapshot produces a BookSnapshotAt — the subscribed frame is skipped.
    assert len(snaps) == 1
    assert snaps[0].yes_bid == 50


def test_replay_events_skips_malformed_payloads() -> None:
    events = [
        (1000, 1, "orderbook_delta", {"msg": "not a dict"}),  # malformed msg
        (1100, 2, "orderbook_delta",
         {"msg": {"side": "yes", "price_dollars": "0.44", "delta_fp": "100"}}),
    ]
    snaps = list(replay_events(events))
    # First is skipped (no msg dict); second applies.
    assert len(snaps) == 1
    assert snaps[0].yes_bid == 44


def test_replay_events_crossed_book_detected() -> None:
    """Real arb signal: yes_bid + no_bid > 100."""
    events = [
        (
            1000, 1, "orderbook_snapshot",
            {"msg": {
                "yes_dollars_fp": [["0.5500", "100.0"]],
                "no_dollars_fp":  [["0.5000", "100.0"]],
            }},
        ),
    ]
    snaps = list(replay_events(events))
    assert snaps[0].crossed_arb_cents == 5  # 55 + 50 - 100
