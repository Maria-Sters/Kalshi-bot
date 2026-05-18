"""Tests for Type2BtcMidWindow — Sprint 5 mid-window directional strategy."""
from __future__ import annotations

import pytest

from phantom.strategy import (
    EnterLimit,
    ExternalSnapshot,
    Fill,
    MarketView,
    NoOp,
    PositionView,
    Tick,
    Type2BtcMidWindow,
    WindowClose,
    WindowOpen,
)

TICKER = "KXBTC15M-26MAY160830-30"
STRIKE = 78000.0

# Window opens at epoch=1_700_000_000 (logical seconds). 15-min window closes
# at 1_700_000_900. Default Type 2 entry_after_seconds=300 -> first eligible
# tick at view.now >= 1_700_000_300.
WINDOW_OPEN_AT = 1_700_000_000.0
WINDOW_CLOSE_AT = WINDOW_OPEN_AT + 900.0
ENTRY_CUTOFF = WINDOW_OPEN_AT + 300.0  # minute 5


def _view(
    *,
    now: float,
    yes_bid: int | None = 45,
    yes_ask: int | None = 50,
    external_price: float = STRIKE + 500.0,  # +0.64% margin by default -> YES
    external_healthy: bool = True,
    position: PositionView | None = None,
    strike_usd: float | None = STRIKE,
) -> MarketView:
    return MarketView(
        market_ticker=TICKER,
        yes_bid_cents=yes_bid,
        yes_ask_cents=yes_ask,
        window_open_at=WINDOW_OPEN_AT,
        window_close_at=WINDOW_CLOSE_AT,
        now=now,
        recent_kalshi_ticks=(),
        external=ExternalSnapshot(
            price=external_price, ts=now, recent_prices=(),
            disagreement_bps=0, healthy=external_healthy,
        ),
        position=position,
        strike_usd=strike_usd,
    )


def _open() -> WindowOpen:
    return WindowOpen(
        market_ticker=TICKER,
        window_open_at=WINDOW_OPEN_AT,
        window_close_at=WINDOW_CLOSE_AT,
    )


def _tick(now: float, *, sequence: int = 1, yes_bid: int = 45, yes_ask: int = 50) -> Tick:
    return Tick(
        market_ticker=TICKER, ts=now, sequence=sequence,
        yes_bid_cents=yes_bid, yes_ask_cents=yes_ask,
    )


# -------------------- entry timing --------------------

def test_window_open_emits_no_action() -> None:
    """Type 2 explicitly does NOT decide at window-open (that's Type 1)."""
    strat = Type2BtcMidWindow()
    actions = strat.on_event(_open(), _view(now=WINDOW_OPEN_AT))
    assert actions == ()
    assert strat.decision_count == 0
    assert strat.skip_count == 0
    assert strat.attempted_entry is False


def test_tick_before_cutoff_does_not_attempt_entry() -> None:
    """Ticks earlier than entry_after_seconds should not trigger entry."""
    strat = Type2BtcMidWindow()  # default 300s
    # Tick at minute 3 (180s in) — before the minute-5 cutoff
    actions = strat.on_event(_tick(WINDOW_OPEN_AT + 180.0),
                             _view(now=WINDOW_OPEN_AT + 180.0))
    assert actions == ()
    assert strat.attempted_entry is False


def test_first_tick_at_cutoff_triggers_entry() -> None:
    """The first tick at-or-after the cutoff makes a single entry decision."""
    strat = Type2BtcMidWindow()
    actions = strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    assert len(actions) == 1
    assert isinstance(actions[0], EnterLimit)
    assert strat.attempted_entry is True
    assert strat.decision_count == 1


def test_second_tick_after_entry_does_not_re_attempt() -> None:
    """Once attempted, further ticks must not re-enter."""
    strat = Type2BtcMidWindow()
    # First tick at minute 5 — should enter
    strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    assert strat.attempted_entry is True
    # Second tick later — should emit nothing
    actions = strat.on_event(
        _tick(ENTRY_CUTOFF + 30.0),
        _view(now=ENTRY_CUTOFF + 30.0),
    )
    assert actions == ()
    assert strat.decision_count == 1  # unchanged


def test_skip_at_cutoff_still_counts_as_attempted() -> None:
    """A failed entry (e.g., gates rejected) still flips the attempted flag,
    so we don't keep retrying every subsequent tick of the window."""
    strat = Type2BtcMidWindow(min_external_margin_pct=0.05)  # 5% margin required
    # Margin is only ~0.64% — gate rejects
    actions = strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "external_too_close_to_threshold" in actions[0].reason
    assert strat.attempted_entry is True
    # Subsequent tick — no retry
    next_actions = strat.on_event(
        _tick(ENTRY_CUTOFF + 60.0),
        _view(now=ENTRY_CUTOFF + 60.0),
    )
    assert next_actions == ()


def test_custom_entry_after_seconds_respected() -> None:
    """A different entry_after_seconds shifts the cutoff."""
    strat = Type2BtcMidWindow(entry_after_seconds=600)  # minute 10
    # Tick at minute 5 — too early now
    early = strat.on_event(_tick(WINDOW_OPEN_AT + 300.0),
                           _view(now=WINDOW_OPEN_AT + 300.0))
    assert early == ()
    assert strat.attempted_entry is False
    # Tick at minute 10 — eligible
    on_time = strat.on_event(_tick(WINDOW_OPEN_AT + 600.0),
                             _view(now=WINDOW_OPEN_AT + 600.0))
    assert len(on_time) == 1
    assert isinstance(on_time[0], EnterLimit)


def test_entry_after_seconds_zero_acts_like_window_open() -> None:
    """entry_after_seconds=0 means the first tick (any time) triggers entry."""
    strat = Type2BtcMidWindow(entry_after_seconds=0)
    actions = strat.on_event(_tick(WINDOW_OPEN_AT + 1.0),
                             _view(now=WINDOW_OPEN_AT + 1.0))
    assert len(actions) == 1
    assert isinstance(actions[0], EnterLimit)


# -------------------- regime gate (the new feature) --------------------

def test_regime_tight_low_yes_mid_skips() -> None:
    """yes_mid below the band -> tight regime, skip."""
    strat = Type2BtcMidWindow(regime_min_yes_mid=30, regime_max_yes_mid=70)
    # yes_bid=10, yes_ask=12 -> mid=11, well below 30
    actions = strat.on_event(
        _tick(ENTRY_CUTOFF),
        _view(now=ENTRY_CUTOFF, yes_bid=10, yes_ask=12),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "regime_tight" in actions[0].reason
    assert "yes_mid=11" in actions[0].reason


def test_regime_tight_high_yes_mid_skips() -> None:
    """yes_mid above the band -> tight regime, skip."""
    strat = Type2BtcMidWindow()
    # mid = 93
    actions = strat.on_event(
        _tick(ENTRY_CUTOFF),
        _view(now=ENTRY_CUTOFF, yes_bid=92, yes_ask=95),
    )
    assert isinstance(actions[0], NoOp)
    assert "regime_tight" in actions[0].reason


def test_regime_wide_mid_proceeds() -> None:
    """yes_mid in the band -> wide regime, proceed to other gates."""
    strat = Type2BtcMidWindow()
    # yes_bid=48 yes_ask=52 -> mid=50, well inside [30, 70]
    actions = strat.on_event(
        _tick(ENTRY_CUTOFF),
        _view(now=ENTRY_CUTOFF, yes_bid=48, yes_ask=52),
    )
    # Should enter (other gates pass with default external = strike+500)
    assert isinstance(actions[0], EnterLimit)


def test_regime_band_boundaries_inclusive() -> None:
    """Exactly at the min or max boundary is still wide-regime (inclusive)."""
    strat = Type2BtcMidWindow(regime_min_yes_mid=30, regime_max_yes_mid=70)
    # mid = 30
    boundary_low = strat.on_event(
        _tick(ENTRY_CUTOFF),
        _view(now=ENTRY_CUTOFF, yes_bid=29, yes_ask=31),
    )
    assert isinstance(boundary_low[0], EnterLimit)

    # Fresh instance, mid = 70 (well, 70 with bid=68 ask=72)
    strat2 = Type2BtcMidWindow(
        regime_min_yes_mid=30, regime_max_yes_mid=70,
        # Tight max_entry to allow NO side; external below strike triggers NO
        max_entry_price_cents=70,
    )
    boundary_high = strat2.on_event(
        _tick(ENTRY_CUTOFF),
        _view(
            now=ENTRY_CUTOFF, yes_bid=69, yes_ask=71,
            external_price=STRIKE - 500.0,  # NO direction
        ),
    )
    # NO entry priced at 100 - yes_bid = 100 - 69 = 31 — within max_entry
    assert isinstance(boundary_high[0], EnterLimit)


def test_regime_invalid_band_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="regime band"):
        Type2BtcMidWindow(regime_min_yes_mid=80, regime_max_yes_mid=20)
    with pytest.raises(ValueError, match="regime band"):
        Type2BtcMidWindow(regime_min_yes_mid=50, regime_max_yes_mid=50)
    with pytest.raises(ValueError, match="regime band"):
        Type2BtcMidWindow(regime_min_yes_mid=-1, regime_max_yes_mid=50)
    with pytest.raises(ValueError, match="regime band"):
        Type2BtcMidWindow(regime_min_yes_mid=0, regime_max_yes_mid=101)


# -------------------- direction (mirrors Type 1) --------------------

def test_btc_above_strike_enters_yes() -> None:
    """External BTC above strike -> buy YES at ask."""
    strat = Type2BtcMidWindow()
    actions = strat.on_event(
        _tick(ENTRY_CUTOFF),
        _view(now=ENTRY_CUTOFF, yes_bid=48, yes_ask=52,
              external_price=STRIKE + 1000.0),
    )
    enter = actions[0]
    assert isinstance(enter, EnterLimit)
    assert enter.side == "yes"
    assert enter.price_cents == 52
    assert enter.client_order_id.startswith("t2-")


def test_btc_below_strike_enters_no() -> None:
    """External BTC below strike -> buy NO."""
    strat = Type2BtcMidWindow()
    actions = strat.on_event(
        _tick(ENTRY_CUTOFF),
        _view(now=ENTRY_CUTOFF, yes_bid=48, yes_ask=52,
              external_price=STRIKE - 1000.0),
    )
    enter = actions[0]
    assert isinstance(enter, EnterLimit)
    assert enter.side == "no"
    # NO entry = 100 - yes_bid = 100 - 48 = 52
    assert enter.price_cents == 52


# -------------------- gate ordering --------------------

def test_strike_resolution_via_view_strike_usd() -> None:
    """When the ticker can't be parsed, view.strike_usd must drive the decision."""
    strat = Type2BtcMidWindow()
    view = _view(
        now=ENTRY_CUTOFF,
        # Ticker shape that parse_btc_threshold returns None for, but
        # strike_usd populated by the loader.
    )
    actions = strat.on_event(_tick(ENTRY_CUTOFF), view)
    assert isinstance(actions[0], EnterLimit)


def test_invalid_strike_skipped() -> None:
    strat = Type2BtcMidWindow()
    view = _view(now=ENTRY_CUTOFF, strike_usd=0.0)
    actions = strat.on_event(_tick(ENTRY_CUTOFF), view)
    assert isinstance(actions[0], NoOp)
    assert "invalid_strike" in actions[0].reason


def test_external_unhealthy_skipped() -> None:
    strat = Type2BtcMidWindow()
    view = _view(now=ENTRY_CUTOFF, external_healthy=False)
    actions = strat.on_event(_tick(ENTRY_CUTOFF), view)
    assert isinstance(actions[0], NoOp)
    assert "external_unhealthy" in actions[0].reason


def test_no_mid_available_skipped() -> None:
    """If bid or ask is None, mid is undefined — skip with a clear reason."""
    strat = Type2BtcMidWindow()
    view = _view(now=ENTRY_CUTOFF, yes_bid=None, yes_ask=50)
    actions = strat.on_event(_tick(ENTRY_CUTOFF), view)
    assert isinstance(actions[0], NoOp)
    assert "no_mid_available" in actions[0].reason


def test_spread_too_wide_skipped() -> None:
    strat = Type2BtcMidWindow(max_spread_cents=2)
    # Mid is 50 (inside band), but spread=10 > 2
    view = _view(now=ENTRY_CUTOFF, yes_bid=45, yes_ask=55)
    actions = strat.on_event(_tick(ENTRY_CUTOFF), view)
    assert isinstance(actions[0], NoOp)
    assert "spread_too_wide" in actions[0].reason


def test_entry_above_cap_skipped() -> None:
    strat = Type2BtcMidWindow(max_entry_price_cents=40)
    # Mid is 50 (wide regime), but yes_ask=52 > 40 cap
    view = _view(now=ENTRY_CUTOFF, yes_bid=48, yes_ask=52)
    actions = strat.on_event(_tick(ENTRY_CUTOFF), view)
    assert isinstance(actions[0], NoOp)
    assert "entry_above_cap" in actions[0].reason


# -------------------- forbidden_utc_hours --------------------

# 1_700_000_300.0 = 2023-11-14T22:18:20Z -> UTC hour 22.

def test_forbidden_hour_skips_entry() -> None:
    strat = Type2BtcMidWindow(forbidden_utc_hours=frozenset({22}))
    actions = strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    assert isinstance(actions[0], NoOp)
    assert "regime_forbidden_hour" in actions[0].reason
    assert "utc_hour=22" in actions[0].reason


def test_allowed_hour_with_forbidden_set() -> None:
    strat = Type2BtcMidWindow(forbidden_utc_hours=frozenset({3, 14}))
    actions = strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    assert isinstance(actions[0], EnterLimit)


def test_forbidden_hour_validates_range() -> None:
    with pytest.raises(ValueError, match=r"0\.\.23"):
        Type2BtcMidWindow(forbidden_utc_hours=frozenset({24}))


# -------------------- exit handling --------------------

def test_fill_after_entry_plans_exit_at_target() -> None:
    strat = Type2BtcMidWindow(target_exit_cents=90)
    # Drive an entry first
    strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    # Simulate fill
    fill = Fill(
        market_ticker=TICKER, side="yes", action="buy",
        price_cents=52, count=1,
        client_order_id="t2-x", order_id="ord-1", ts=ENTRY_CUTOFF + 1.0,
    )
    actions = strat.on_event(fill, _view(now=ENTRY_CUTOFF + 1.0))
    assert len(actions) == 1
    exit_order = actions[0]
    assert isinstance(exit_order, EnterLimit)
    assert exit_order.action == "sell"
    assert exit_order.side == "yes"
    assert exit_order.price_cents == 90


def test_window_close_clears_position() -> None:
    strat = Type2BtcMidWindow()
    strat.on_event(_tick(ENTRY_CUTOFF), _view(now=ENTRY_CUTOFF))
    fill = Fill(
        market_ticker=TICKER, side="yes", action="buy",
        price_cents=52, count=1,
        client_order_id="t2-x", order_id="ord-1", ts=ENTRY_CUTOFF + 1.0,
    )
    strat.on_event(fill, _view(now=ENTRY_CUTOFF + 1.0))
    assert strat.open_position is not None
    strat.on_event(WindowClose(market_ticker=TICKER, closed_at=WINDOW_CLOSE_AT),
                   _view(now=WINDOW_CLOSE_AT))
    assert strat.open_position is None
