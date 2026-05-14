from __future__ import annotations

from phantom.backtest.fills import FillSimulator, SimulatedFill, _order_fills
from phantom.strategy.actions import EnterLimit


def _buy_yes(price: int = 50, *, count: int = 1, cid: str = "c1") -> EnterLimit:
    return EnterLimit(
        market_ticker="M", side="yes", price_cents=price, count=count,
        client_order_id=cid, action="buy",
    )


def _buy_no(price: int = 50, *, count: int = 1, cid: str = "c1") -> EnterLimit:
    return EnterLimit(
        market_ticker="M", side="no", price_cents=price, count=count,
        client_order_id=cid, action="buy",
    )


def _sell_yes(price: int = 60, *, count: int = 1, cid: str = "c1") -> EnterLimit:
    return EnterLimit(
        market_ticker="M", side="yes", price_cents=price, count=count,
        client_order_id=cid, action="sell",
    )


def _sell_no(price: int = 60, *, count: int = 1, cid: str = "c1") -> EnterLimit:
    return EnterLimit(
        market_ticker="M", side="no", price_cents=price, count=count,
        client_order_id=cid, action="sell",
    )


# -------------------- _order_fills predicate --------------------

def test_buy_yes_fills_when_ask_at_or_below_limit() -> None:
    assert _order_fills(_buy_yes(50), yes_bid_cents=49, yes_ask_cents=50) is True
    assert _order_fills(_buy_yes(50), yes_bid_cents=48, yes_ask_cents=49) is True
    assert _order_fills(_buy_yes(50), yes_bid_cents=49, yes_ask_cents=51) is False


def test_buy_no_fills_against_no_ask() -> None:
    """NO_ask = 100 - yes_bid."""
    # buy NO at 40: fills when (100 - yes_bid) <= 40 -> yes_bid >= 60
    assert _order_fills(_buy_no(40), yes_bid_cents=60, yes_ask_cents=61) is True
    assert _order_fills(_buy_no(40), yes_bid_cents=70, yes_ask_cents=71) is True
    assert _order_fills(_buy_no(40), yes_bid_cents=59, yes_ask_cents=60) is False


def test_sell_yes_fills_when_bid_at_or_above_limit() -> None:
    assert _order_fills(_sell_yes(60), yes_bid_cents=60, yes_ask_cents=61) is True
    assert _order_fills(_sell_yes(60), yes_bid_cents=70, yes_ask_cents=71) is True
    assert _order_fills(_sell_yes(60), yes_bid_cents=59, yes_ask_cents=60) is False


def test_sell_no_fills_against_no_bid() -> None:
    """NO_bid = 100 - yes_ask."""
    # sell NO at 60: fills when (100 - yes_ask) >= 60 -> yes_ask <= 40
    assert _order_fills(_sell_no(60), yes_bid_cents=39, yes_ask_cents=40) is True
    assert _order_fills(_sell_no(60), yes_bid_cents=30, yes_ask_cents=31) is True
    assert _order_fills(_sell_no(60), yes_bid_cents=40, yes_ask_cents=41) is False


def test_buy_yes_no_fill_with_missing_ask() -> None:
    assert _order_fills(_buy_yes(50), yes_bid_cents=49, yes_ask_cents=None) is False


def test_buy_no_no_fill_with_missing_bid() -> None:
    assert _order_fills(_buy_no(40), yes_bid_cents=None, yes_ask_cents=50) is False


def test_sell_yes_no_fill_with_missing_bid() -> None:
    assert _order_fills(_sell_yes(60), yes_bid_cents=None, yes_ask_cents=70) is False


def test_sell_no_no_fill_with_missing_ask() -> None:
    assert _order_fills(_sell_no(60), yes_bid_cents=30, yes_ask_cents=None) is False


# -------------------- FillSimulator state --------------------

def test_submit_returns_unique_ascending_order_ids() -> None:
    sim = FillSimulator()
    a = sim.submit(_buy_yes(50))
    b = sim.submit(_buy_yes(50))
    assert a != b
    assert a == "sim-000000"
    assert b == "sim-000001"


def test_open_orders_reflects_submissions() -> None:
    sim = FillSimulator()
    sim.submit(_buy_yes(50))
    sim.submit(_buy_yes(51))
    assert len(sim.open_orders) == 2


def test_open_orders_is_a_snapshot_not_a_live_view() -> None:
    sim = FillSimulator()
    sim.submit(_buy_yes(50))
    snapshot = sim.open_orders
    sim.submit(_buy_yes(51))
    assert len(snapshot) == 1  # caller's snapshot unchanged


def test_cancel_returns_true_for_open_order() -> None:
    sim = FillSimulator()
    oid = sim.submit(_buy_yes(50))
    assert sim.cancel(oid) is True
    assert len(sim.open_orders) == 0


def test_cancel_returns_false_for_unknown_id() -> None:
    sim = FillSimulator()
    assert sim.cancel("nope") is False


# -------------------- step() emits fills --------------------

def test_step_emits_no_fills_when_no_orders_cross() -> None:
    sim = FillSimulator()
    sim.submit(_buy_yes(50))
    out = sim.step(ts=1.0, yes_bid_cents=40, yes_ask_cents=51)
    assert out == []
    assert len(sim.open_orders) == 1


def test_step_emits_fill_when_order_crosses_and_removes_it() -> None:
    sim = FillSimulator()
    sim.submit(_buy_yes(50, cid="cid1"))
    out = sim.step(ts=2.0, yes_bid_cents=49, yes_ask_cents=50)
    assert len(out) == 1
    fill = out[0]
    assert isinstance(fill, SimulatedFill)
    assert fill.side == "yes"
    assert fill.action == "buy"
    assert fill.price_cents == 50
    assert fill.client_order_id == "cid1"
    assert fill.ts == 2.0
    # Order should be removed.
    assert len(sim.open_orders) == 0


def test_step_emits_multiple_fills_in_insertion_order() -> None:
    sim = FillSimulator()
    sim.submit(_buy_yes(50, cid="a"))
    sim.submit(_buy_yes(50, cid="b"))
    out = sim.step(ts=1.0, yes_bid_cents=49, yes_ask_cents=50)
    assert len(out) == 2
    assert out[0].client_order_id == "a"
    assert out[1].client_order_id == "b"


def test_step_fills_entry_and_exit_in_same_tick() -> None:
    """If bid >= sell_limit AND ask <= buy_limit at same tick, both fill."""
    sim = FillSimulator()
    sim.submit(_buy_yes(60, cid="entry"))
    sim.submit(_sell_yes(50, cid="exit"))
    out = sim.step(ts=1.0, yes_bid_cents=55, yes_ask_cents=58)
    # Buy YES at 60 fills (ask 58 <= 60); sell YES at 50 fills (bid 55 >= 50)
    assert len(out) == 2


def test_step_does_not_fill_after_cancel() -> None:
    sim = FillSimulator()
    oid = sim.submit(_buy_yes(50))
    sim.cancel(oid)
    out = sim.step(ts=1.0, yes_bid_cents=49, yes_ask_cents=50)
    assert out == []
