"""Sprint 4 Day 6 — PoolStrategyAdapter tests.

Strategy: build `AcceptedTick` fixtures directly (no pool spin-up
needed) and exercise the adapter's translate + check_for_window_close
methods against a deterministic injected clock.
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from phantom.kalshi.pool.frame import AcceptedTick
from phantom.live import PoolStrategyAdapter
from phantom.strategy.events import Tick, WindowClose, WindowOpen

# -------------------- helpers --------------------

KXBTC_TICKER = "KXBTC-26MAY1417-T90000.00"

# 2026-05-14T17:00:00Z = window close for the test ticker above.
KXBTC_CLOSE_EPOCH = datetime(2026, 5, 14, 17, tzinfo=UTC).timestamp()
KXBTC_OPEN_EPOCH = KXBTC_CLOSE_EPOCH - 3600


def _tick(
    *,
    market_ticker: str = KXBTC_TICKER,
    sequence: int = 1,
    yes_bid: int | None = 50,
    yes_ask: int | None = 51,
    received_at: float = 1.0,
    conn_id: str = "conn-0",
    payload_type: str = "orderbook_snapshot",
    extra_msg: dict | None = None,
) -> AcceptedTick:
    msg: dict[str, object] = {"market_ticker": market_ticker, "seq": sequence}
    if yes_bid is not None:
        msg["yes_bid"] = yes_bid
    if yes_ask is not None:
        msg["yes_ask"] = yes_ask
    if extra_msg:
        msg.update(extra_msg)
    return AcceptedTick(
        conn_id=conn_id,
        received_at=received_at,
        market_ticker=market_ticker,
        sequence=sequence,
        payload={"type": payload_type, "msg": msg},
    )


# -------------------- first-tick onboarding --------------------

def test_first_tick_emits_window_open_and_tick() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    events = adapter.translate(_tick())
    assert len(events) == 2
    assert isinstance(events[0], WindowOpen)
    assert events[0].market_ticker == KXBTC_TICKER
    assert events[0].window_open_at == pytest.approx(KXBTC_OPEN_EPOCH)
    assert events[0].window_close_at == pytest.approx(KXBTC_CLOSE_EPOCH)
    assert isinstance(events[1], Tick)
    assert events[1].sequence == 1
    assert events[1].yes_bid_cents == 50
    assert events[1].yes_ask_cents == 51


def test_first_tick_records_market_state() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick(sequence=42))
    assert adapter.tracked_markets == 1
    state = adapter.state_for(KXBTC_TICKER)
    assert state is not None
    assert state.market_ticker == KXBTC_TICKER
    assert state.last_sequence == 42
    assert state.seen_ticks == 1
    assert state.closed is False


# -------------------- subsequent ticks --------------------

def test_subsequent_tick_only_emits_tick() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick(sequence=1, yes_bid=50, yes_ask=51))
    events = adapter.translate(_tick(sequence=2, yes_bid=51, yes_ask=52))
    assert len(events) == 1
    assert isinstance(events[0], Tick)
    assert events[0].sequence == 2
    assert events[0].yes_bid_cents == 51


def test_tick_count_increments_with_each_translation() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    for i in range(5):
        adapter.translate(_tick(sequence=i + 1))
    state = adapter.state_for(KXBTC_TICKER)
    assert state is not None
    assert state.seen_ticks == 5
    assert state.last_sequence == 5


# -------------------- ticker filtering --------------------

def test_non_kxbtc_ticker_yields_zero_events() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: 1700.0)
    events = adapter.translate(_tick(market_ticker="KXSPX-26MAY1417-T5000.00"))
    assert events == ()
    assert adapter.tracked_markets == 0


def test_b_prefix_ticker_yields_zero_events() -> None:
    """KXBTC range markets (B-prefix) need a different strategy."""
    adapter = PoolStrategyAdapter(clock=lambda: 1700.0)
    events = adapter.translate(_tick(market_ticker="KXBTC-26MAY1417-B90000"))
    assert events == ()
    assert adapter.tracked_markets == 0


def test_malformed_ticker_yields_zero_events() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: 1700.0)
    events = adapter.translate(_tick(market_ticker="totally-wrong-format"))
    assert events == ()


def test_kxbtc_ticker_with_unparseable_datehour_yields_zero_events() -> None:
    """T-prefix matches, but the datehour can't be decoded (bad month)."""
    adapter = PoolStrategyAdapter(clock=lambda: 1700.0)
    events = adapter.translate(_tick(market_ticker="KXBTC-26FOO1417-T90000.00"))
    assert events == ()


# -------------------- window close --------------------

def test_check_for_window_close_before_close_at_emits_nothing() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick())
    # Move clock forward but still before close.
    adapter.clock = lambda: KXBTC_CLOSE_EPOCH - 60
    assert adapter.check_for_window_close() == ()


def test_check_for_window_close_after_close_at_emits_close_event() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick())
    adapter.clock = lambda: KXBTC_CLOSE_EPOCH + 1
    events = adapter.check_for_window_close()
    assert len(events) == 1
    assert isinstance(events[0], WindowClose)
    assert events[0].market_ticker == KXBTC_TICKER
    assert events[0].closed_at == pytest.approx(KXBTC_CLOSE_EPOCH)
    assert events[0].resolution == "unresolved"


def test_window_close_only_fires_once_per_market() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick())
    adapter.clock = lambda: KXBTC_CLOSE_EPOCH + 1
    first = adapter.check_for_window_close()
    second = adapter.check_for_window_close()
    assert len(first) == 1
    assert second == ()


def test_ticks_after_window_close_are_dropped() -> None:
    """Once the adapter has emitted WindowClose for a market, further
    AcceptedTicks for it produce no strategy events."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick(sequence=1))
    adapter.clock = lambda: KXBTC_CLOSE_EPOCH + 1
    adapter.check_for_window_close()
    # Pretend a late tick arrives.
    events = adapter.translate(_tick(sequence=99))
    assert events == ()


def test_closed_market_count_increments_on_close() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick())
    assert adapter.closed_markets == 0
    adapter.clock = lambda: KXBTC_CLOSE_EPOCH + 1
    adapter.check_for_window_close()
    assert adapter.closed_markets == 1


# -------------------- multiple markets --------------------

def test_multiple_markets_tracked_independently() -> None:
    """Two KXBTC markets onboard separately with their own state."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    a = adapter.translate(_tick(market_ticker="KXBTC-26MAY1417-T90000.00", sequence=1))
    b = adapter.translate(_tick(market_ticker="KXBTC-26MAY1418-T90500.00", sequence=1))
    assert any(isinstance(e, WindowOpen) for e in a)
    assert any(isinstance(e, WindowOpen) for e in b)
    assert adapter.tracked_markets == 2


def test_window_close_fires_for_each_closed_market() -> None:
    """Two markets pass their close_at at the same clock check."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick(market_ticker="KXBTC-26MAY1417-T90000.00"))
    adapter.translate(_tick(market_ticker="KXBTC-26MAY1418-T90500.00"))
    # Move clock past both close times (May 14 18:00).
    adapter.clock = lambda: datetime(2026, 5, 14, 19, tzinfo=UTC).timestamp()
    events = adapter.check_for_window_close()
    assert len(events) == 2
    closed_tickers = {e.market_ticker for e in events if isinstance(e, WindowClose)}
    assert closed_tickers == {
        "KXBTC-26MAY1417-T90000.00",
        "KXBTC-26MAY1418-T90500.00",
    }


# -------------------- payload edge cases --------------------

def test_payload_without_msg_field_emits_tick_with_none_fields() -> None:
    """AcceptedTick.payload missing 'msg' → Tick emits with None bid/ask."""
    tick = AcceptedTick(
        conn_id="c", received_at=1.0,
        market_ticker=KXBTC_TICKER, sequence=1,
        payload={"type": "orderbook_snapshot"},  # no 'msg'
    )
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    events = adapter.translate(tick)
    # WindowOpen + Tick; Tick has None bid/ask.
    assert len(events) == 2
    assert isinstance(events[1], Tick)
    assert events[1].yes_bid_cents is None
    assert events[1].yes_ask_cents is None


def test_payload_with_non_numeric_bid_emits_tick_with_none_bid() -> None:
    """Defensive: garbage yes_bid → None on the Tick event."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    tick = AcceptedTick(
        conn_id="c", received_at=1.0,
        market_ticker=KXBTC_TICKER, sequence=1,
        payload={"type": "orderbook_snapshot", "msg": {"yes_bid": "garbage", "yes_ask": 51}},
    )
    events = adapter.translate(tick)
    assert isinstance(events[1], Tick)
    assert events[1].yes_bid_cents is None
    assert events[1].yes_ask_cents == 51


def test_payload_with_missing_bid_only_yields_tick_with_partial_data() -> None:
    """yes_ask present, yes_bid absent → Tick(bid=None, ask=51)."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    events = adapter.translate(_tick(yes_bid=None, yes_ask=51))
    assert isinstance(events[1], Tick)
    assert events[1].yes_bid_cents is None
    assert events[1].yes_ask_cents == 51


# -------------------- forget / state-reset --------------------

def test_forget_removes_market_state() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick())
    assert adapter.tracked_markets == 1
    adapter.forget(KXBTC_TICKER)
    assert adapter.tracked_markets == 0


def test_forget_is_idempotent_for_unknown_ticker() -> None:
    adapter = PoolStrategyAdapter(clock=lambda: 1.0)
    # Doesn't raise.
    adapter.forget("KXBTC-99XXX9999-T0.00")
    adapter.forget("KXBTC-99XXX9999-T0.00")


def test_forgotten_market_reonboards_as_new() -> None:
    """After forget(), the next tick triggers a fresh WindowOpen."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 5)
    adapter.translate(_tick(sequence=1))
    adapter.forget(KXBTC_TICKER)
    events = adapter.translate(_tick(sequence=10))
    assert len(events) == 2
    assert isinstance(events[0], WindowOpen)
    state = adapter.state_for(KXBTC_TICKER)
    assert state is not None
    assert state.last_sequence == 10


# -------------------- tick.ts uses clock --------------------

def test_tick_ts_comes_from_injected_clock_not_accepted_tick_received_at() -> None:
    """AcceptedTick.received_at is monotonic; the strategy wants epoch wall-clock."""
    adapter = PoolStrategyAdapter(clock=lambda: KXBTC_OPEN_EPOCH + 123.5)
    tick = AcceptedTick(
        conn_id="c", received_at=999_999.0,  # monotonic, unrelated to clock
        market_ticker=KXBTC_TICKER, sequence=1,
        payload={"type": "orderbook_snapshot", "msg": {"yes_bid": 50, "yes_ask": 51}},
    )
    events = adapter.translate(tick)
    tick_event = events[1]
    assert isinstance(tick_event, Tick)
    assert tick_event.ts == pytest.approx(KXBTC_OPEN_EPOCH + 123.5)
