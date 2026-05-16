from __future__ import annotations

import pytest

from phantom.strategy import (
    EnterLimit,
    ExitLadder,
    ExitLeg,
    ExternalSnapshot,
    Fill,
    MarketView,
    NoOp,
    OrderRejected,
    PositionView,
    Tick,
    Type1BtcWindowOpen,
    WindowClose,
    WindowOpen,
    three_leg,
)

# A KXBTC ticker we'll re-use. Threshold $90,000 makes the margin math easy.
TICKER = "KXBTC-26MAY1417-T90000.00"
THRESHOLD = 90000.0


def _view(
    *,
    yes_bid: int | None = 50,
    yes_ask: int | None = 51,
    external_price: float = THRESHOLD,
    external_healthy: bool = True,
    position: PositionView | None = None,
    ticker: str = TICKER,
    strike_usd: float | None = None,
    now: float = 0.0,
) -> MarketView:
    return MarketView(
        market_ticker=ticker,
        yes_bid_cents=yes_bid,
        yes_ask_cents=yes_ask,
        window_open_at=0.0,
        window_close_at=3600.0,
        now=now,
        recent_kalshi_ticks=(),
        external=ExternalSnapshot(
            price=external_price, ts=0.0, recent_prices=(),
            disagreement_bps=0, healthy=external_healthy,
        ),
        position=position,
        strike_usd=strike_usd,
    )


def _open(market_ticker: str = TICKER) -> WindowOpen:
    return WindowOpen(market_ticker=market_ticker, window_open_at=0.0, window_close_at=3600.0)


# -------------------- happy-path entries --------------------

def test_btc_well_above_threshold_enters_yes() -> None:
    """BTC $94,500 vs threshold $90,000 (+5% margin) -> high P(YES) -> buy YES at ask."""
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    view = _view(yes_bid=50, yes_ask=51, external_price=94_500.0)
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, EnterLimit)
    assert a.side == "yes"
    assert a.action == "buy"
    assert a.price_cents == 51       # yes_ask
    assert a.count == 1
    assert a.client_order_id.startswith("t1-")
    assert strat.decision_count == 1


def test_btc_well_below_threshold_enters_no() -> None:
    """BTC $85,500 vs threshold $90,000 (-5% margin) -> high P(NO) -> buy NO."""
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    view = _view(yes_bid=50, yes_ask=51, external_price=85_500.0)
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, EnterLimit)
    assert a.side == "no"
    assert a.action == "buy"
    # NO ask = 100 - yes_bid = 100 - 50 = 50
    assert a.price_cents == 50


# -------------------- entry gates (skips) --------------------

def test_skip_when_ticker_unparseable() -> None:
    """Unparseable ticker + no view.strike_usd → skip with unparseable_ticker."""
    strat = Type1BtcWindowOpen()
    view = _view(ticker="NOT-A-BTC-TICKER")
    actions = strat.on_event(WindowOpen(
        market_ticker="NOT-A-BTC-TICKER", window_open_at=0.0, window_close_at=1.0,
    ), view)
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "unparseable_ticker" in actions[0].reason
    assert strat.skip_count == 1
    assert strat.decision_count == 0


# -------------------- Sprint 4 Day 8: strike via view.strike_usd ----------

def test_kxbtc15m_ticker_with_strike_in_view_enters_yes() -> None:
    """KXBTC15M tickers can't be parsed for strike — must read from view.strike_usd.

    With external BTC well above the view-provided strike, Type 1 enters YES.
    """
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    view = _view(
        ticker="KXBTC15M-26MAY160830-30",  # unparseable for strike
        strike_usd=78_000.0,                # provided via view
        yes_bid=50, yes_ask=51,
        external_price=82_000.0,            # +5.13% margin -> YES
    )
    actions = strat.on_event(WindowOpen(
        market_ticker="KXBTC15M-26MAY160830-30",
        window_open_at=0.0, window_close_at=900.0,
    ), view)
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, EnterLimit)
    assert a.side == "yes"
    assert a.price_cents == 51
    assert strat.decision_count == 1


def test_kxbtc15m_ticker_with_strike_in_view_enters_no() -> None:
    """KXBTC15M ticker + below-strike external → NO entry via view.strike_usd."""
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    view = _view(
        ticker="KXBTC15M-26MAY160830-30",
        strike_usd=78_000.0,
        yes_bid=50, yes_ask=51,
        external_price=74_000.0,            # -5.13% margin -> NO
    )
    actions = strat.on_event(WindowOpen(
        market_ticker="KXBTC15M-26MAY160830-30",
        window_open_at=0.0, window_close_at=900.0,
    ), view)
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, EnterLimit)
    assert a.side == "no"
    # NO ask = 100 - yes_bid = 50
    assert a.price_cents == 50


def test_view_strike_usd_takes_priority_over_ticker_parsing() -> None:
    """When BOTH the ticker is parseable AND view.strike_usd is set, the view wins.

    Lets the loader override the ticker-encoded strike if the market record
    has a more authoritative value (rare but possible).
    """
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    # Ticker says $90,000, but view says $85,000. External at $90k is +5.88%
    # above the view strike (a real margin) — would have been 0% vs ticker.
    view = _view(
        ticker=TICKER,           # parseable, says 90000
        strike_usd=85_000.0,     # view says 85000 — should win
        yes_bid=50, yes_ask=51,
        external_price=90_000.0,
    )
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    a = actions[0]
    # If view had been ignored, margin = 0% < 0.5% min → would have skipped.
    # Entry firing proves view.strike_usd took priority.
    assert isinstance(a, EnterLimit)
    assert a.side == "yes"


def test_invalid_strike_in_view_skipped() -> None:
    """A non-positive strike_usd should be defensive-rejected."""
    strat = Type1BtcWindowOpen()
    view = _view(
        ticker="KXBTC15M-26MAY160830-30",
        strike_usd=0.0,
        external_price=80_000.0,
    )
    actions = strat.on_event(WindowOpen(
        market_ticker="KXBTC15M-26MAY160830-30",
        window_open_at=0.0, window_close_at=900.0,
    ), view)
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "invalid_strike" in actions[0].reason


def test_skip_when_external_unhealthy() -> None:
    strat = Type1BtcWindowOpen()
    view = _view(external_healthy=False, external_price=95_000.0)
    actions = strat.on_event(_open(), view)
    assert isinstance(actions[0], NoOp)
    assert "external_unhealthy" in actions[0].reason


def test_skip_when_external_too_close_to_threshold() -> None:
    """BTC within 0.5% of threshold = coinflip territory."""
    strat = Type1BtcWindowOpen(min_external_margin_pct=0.005)
    # 0.2% above — within the 0.5% buffer.
    view = _view(external_price=THRESHOLD * 1.002)
    actions = strat.on_event(_open(), view)
    assert isinstance(actions[0], NoOp)
    assert "too_close_to_threshold" in actions[0].reason


def test_skip_when_spread_too_wide() -> None:
    """Spread > max_spread_cents -> refuse to cross."""
    strat = Type1BtcWindowOpen(max_spread_cents=5)
    view = _view(yes_bid=40, yes_ask=60, external_price=94_500.0)  # 20c spread
    actions = strat.on_event(_open(), view)
    assert isinstance(actions[0], NoOp)
    assert "spread_too_wide" in actions[0].reason


def test_skip_when_entry_above_85c_cap() -> None:
    """Playbook rule: never enter above 85c, even with a clear edge."""
    strat = Type1BtcWindowOpen(max_entry_price_cents=85, max_spread_cents=2)
    # YES ask at 90c -> above cap.
    view = _view(yes_bid=89, yes_ask=90, external_price=99_000.0)
    actions = strat.on_event(_open(), view)
    assert isinstance(actions[0], NoOp)
    assert "entry_above_cap" in actions[0].reason


def test_skip_when_confidence_below_required_wr() -> None:
    """Low slope -> low confidence -> can't beat the breakeven WR."""
    strat = Type1BtcWindowOpen(
        confidence_slope=0.5,  # very low slope: 5% margin -> ~52.5% conf
        max_spread_cents=2,
    )
    # 5% margin + low slope = confidence ~52.5%. Entry at 60c requires WR ~62.5%. Skip.
    view = _view(yes_bid=59, yes_ask=60, external_price=THRESHOLD * 1.05)
    actions = strat.on_event(_open(), view)
    assert isinstance(actions[0], NoOp)
    assert "confidence_below_required_wr" in actions[0].reason


def test_skip_when_no_yes_bid_for_no_side() -> None:
    """Buying NO requires yes_bid (NO ask = 100 - yes_bid). Missing bid -> skip."""
    strat = Type1BtcWindowOpen()
    view = _view(yes_bid=None, yes_ask=50, external_price=85_500.0)
    actions = strat.on_event(_open(), view)
    assert isinstance(actions[0], NoOp)
    assert "no_yes_bid_for_no_side" in actions[0].reason


# -------------------- ticks and other events --------------------

def test_tick_event_returns_empty_tuple() -> None:
    """Type 1 ignores mid-window tick events entirely."""
    strat = Type1BtcWindowOpen()
    view = _view()
    actions = strat.on_event(
        Tick(market_ticker=TICKER, ts=1.0, sequence=1, yes_bid_cents=50, yes_ask_cents=51),
        view,
    )
    assert actions == ()


def test_order_rejected_records_skip_and_emits_noop() -> None:
    strat = Type1BtcWindowOpen()
    view = _view()
    actions = strat.on_event(
        OrderRejected(
            client_order_id="cid", market_ticker=TICKER,
            reason="insufficient_balance", raw_message="...", ts=1.0,
        ),
        view,
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "insufficient_balance" in actions[0].reason
    assert strat.skip_count == 1


# -------------------- fill + exit planning --------------------

def test_fill_plans_exit_at_target() -> None:
    """When the entry fills, plan one sell at target_exit_cents."""
    strat = Type1BtcWindowOpen(target_exit_cents=75)  # exit early instead of full resolution
    view = _view()
    fill = Fill(
        order_id="ord1", client_order_id="cid1", market_ticker=TICKER,
        side="yes", price_cents=40, count=1, ts=1.0,
    )
    actions = strat.on_event(fill, view)
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, EnterLimit)
    assert a.action == "sell"
    assert a.side == "yes"
    assert a.price_cents == 75
    assert a.count == 1
    # State updated.
    assert strat.open_position is not None
    assert strat.open_position.exit_order_placed is True


def test_fill_no_side_plans_exit_at_complement() -> None:
    """For a NO position, exit price = 100 - target."""
    strat = Type1BtcWindowOpen(target_exit_cents=80)
    view = _view()
    fill = Fill(
        order_id="ord1", client_order_id="cid1", market_ticker=TICKER,
        side="no", price_cents=40, count=1, ts=1.0,
    )
    actions = strat.on_event(fill, view)
    assert isinstance(actions[0], EnterLimit)
    assert actions[0].side == "no"
    assert actions[0].action == "sell"
    assert actions[0].price_cents == 20  # 100 - 80


def test_fill_with_target_100_does_not_emit_exit_order() -> None:
    """target_exit_cents=100 means hold to resolution; runner handles it."""
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    view = _view()
    fill = Fill(
        order_id="ord1", client_order_id="cid1", market_ticker=TICKER,
        side="yes", price_cents=40, count=1, ts=1.0,
    )
    actions = strat.on_event(fill, view)
    assert actions == ()
    # But state is still tracked.
    assert strat.open_position is not None
    assert strat.open_position.exit_order_placed is False


def test_second_partial_fill_aggregates_count_no_new_exit() -> None:
    """Partial fills accumulate; we don't re-plan the exit on each."""
    strat = Type1BtcWindowOpen(target_exit_cents=75)
    view = _view()
    fill1 = Fill(
        order_id="ord1", client_order_id="cid1", market_ticker=TICKER,
        side="yes", price_cents=40, count=2, ts=1.0,
    )
    strat.on_event(fill1, view)  # plans exit for count=2
    fill2 = Fill(
        order_id="ord1", client_order_id="cid1", market_ticker=TICKER,
        side="yes", price_cents=40, count=3, ts=1.1,
    )
    actions = strat.on_event(fill2, view)
    # No new exit; state count incremented.
    assert actions == ()
    assert strat.open_position is not None
    assert strat.open_position.count == 5


# -------------------- window-close + report --------------------

def test_window_close_clears_position_and_returns_report() -> None:
    strat = Type1BtcWindowOpen()
    view = _view(external_price=95_000.0)
    strat.on_event(_open(), view)  # one decision
    strat.on_event(Fill(
        order_id="o", client_order_id="c", market_ticker=TICKER,
        side="yes", price_cents=51, count=1, ts=1.0,
    ), view)
    # Close
    actions = strat.on_event(WindowClose(market_ticker=TICKER, closed_at=3600.0), view)
    assert actions == ()
    report = strat.on_window_close(view)
    assert report.market_ticker == TICKER
    assert report.decisions == 1
    assert report.notes["position_open"] == "0"  # cleared by WindowClose


def test_window_close_report_when_no_decisions() -> None:
    strat = Type1BtcWindowOpen()
    report = strat.on_window_close(_view())
    assert report.decisions == 0
    assert report.skips == 0


# -------------------- constructor validation --------------------

def test_constructor_rejects_max_entry_out_of_range() -> None:
    with pytest.raises(ValueError, match="max_entry_price_cents"):
        Type1BtcWindowOpen(max_entry_price_cents=0)
    with pytest.raises(ValueError, match="max_entry_price_cents"):
        Type1BtcWindowOpen(max_entry_price_cents=100)


def test_constructor_rejects_negative_margin() -> None:
    with pytest.raises(ValueError, match="min_external_margin_pct"):
        Type1BtcWindowOpen(min_external_margin_pct=-0.01)


def test_constructor_rejects_zero_size() -> None:
    with pytest.raises(ValueError, match="size_per_entry"):
        Type1BtcWindowOpen(size_per_entry=0)


def test_constructor_rejects_invalid_target_exit() -> None:
    with pytest.raises(ValueError, match="target_exit_cents"):
        Type1BtcWindowOpen(target_exit_cents=0)
    with pytest.raises(ValueError, match="target_exit_cents"):
        Type1BtcWindowOpen(target_exit_cents=101)


# -------------------- conforms to Strategy Protocol --------------------

def test_type1_satisfies_strategy_protocol() -> None:
    """Runtime check: Type1BtcWindowOpen is a Strategy."""
    from phantom.strategy import Strategy
    strat = Type1BtcWindowOpen()
    assert isinstance(strat, Strategy)


def test_type1_name_attribute() -> None:
    assert Type1BtcWindowOpen.name == "type1_btc_window_open"


# -------------------- Day 6: exit_ladder --------------------

def _entry_fill(side="yes", count=10) -> Fill:
    return Fill(
        order_id="ord1", client_order_id="cid1", market_ticker=TICKER,
        side=side, price_cents=40, count=count, ts=1.0,
    )


def test_exit_ladder_none_keeps_single_exit_behavior() -> None:
    """Default exit_ladder=None must match Sprint 2 single-exit at target."""
    strat = Type1BtcWindowOpen(target_exit_cents=75)  # no ladder
    actions = strat.on_event(_entry_fill(side="yes", count=10), _view())
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, EnterLimit)
    assert a.action == "sell"
    assert a.side == "yes"
    assert a.price_cents == 75
    assert a.count == 10


def test_three_leg_ladder_yes_emits_three_sells() -> None:
    """30/30/40 ladder at 60/65/70 on a YES fill of 10 -> 3 sells at 60/65/70."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    actions = strat.on_event(_entry_fill(side="yes", count=10), _view())
    assert len(actions) == 3
    enters = [a for a in actions if isinstance(a, EnterLimit)]
    assert len(enters) == 3
    assert [e.price_cents for e in enters] == [60, 65, 70]
    assert [e.count for e in enters] == [3, 3, 4]
    assert all(e.action == "sell" for e in enters)
    assert all(e.side == "yes" for e in enters)


def test_three_leg_ladder_no_mirrors_prices() -> None:
    """NO-side ladder uses (100 - leg.price_cents) for each leg, same as single-exit."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    actions = strat.on_event(_entry_fill(side="no", count=10), _view())
    enters = [a for a in actions if isinstance(a, EnterLimit)]
    assert len(enters) == 3
    # 60c YES-target -> 40c on NO side, etc.
    assert [e.price_cents for e in enters] == [40, 35, 30]
    assert [e.count for e in enters] == [3, 3, 4]
    assert all(e.side == "no" for e in enters)


def test_ladder_with_hundred_leg_omits_that_legs_order() -> None:
    """A leg at 100c is hold-to-resolution; no sell emitted, but its count is reserved."""
    ladder = ExitLadder(legs=(
        ExitLeg(fraction=0.5, price_cents=70),
        ExitLeg(fraction=0.5, price_cents=100),  # hold to resolution
    ))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    actions = strat.on_event(_entry_fill(side="yes", count=10), _view())
    enters = [a for a in actions if isinstance(a, EnterLimit)]
    assert len(enters) == 1
    assert enters[0].price_cents == 70
    assert enters[0].count == 5  # 50% of 10 — the other half stays held


def test_ladder_with_all_hundred_legs_emits_nothing() -> None:
    """Pure hold-to-resolution ladder degenerates to no orders."""
    ladder = ExitLadder(legs=(
        ExitLeg(fraction=0.5, price_cents=100),
        ExitLeg(fraction=0.5, price_cents=100),
    ))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    actions = strat.on_event(_entry_fill(side="yes", count=10), _view())
    assert actions == ()
    # Position should still be recorded so window-close knows we held.
    assert strat.open_position is not None
    assert strat.open_position.exit_order_placed is False


def test_ladder_zero_count_leg_is_skipped() -> None:
    """allocate may produce a 0-count leg for tiny fractions on small totals.

    On a single contract with a 90/10 split, leg 0 gets 1 and leg 1 gets 0.
    The strategy must not emit a count=0 EnterLimit.
    """
    ladder = ExitLadder(legs=(
        ExitLeg(fraction=0.9, price_cents=60),
        ExitLeg(fraction=0.1, price_cents=70),
    ))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    actions = strat.on_event(_entry_fill(side="yes", count=1), _view())
    enters = [a for a in actions if isinstance(a, EnterLimit)]
    assert len(enters) == 1
    assert enters[0].count == 1
    assert enters[0].price_cents == 60


def test_ladder_legs_share_position_state_via_exit_order_placed() -> None:
    """After emitting any ladder leg, exit_order_placed must be True."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    strat.on_event(_entry_fill(side="yes", count=10), _view())
    assert strat.open_position is not None
    assert strat.open_position.exit_order_placed is True


def test_ladder_client_order_ids_are_unique_across_legs() -> None:
    """Each leg's EnterLimit must have its own client_order_id."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    strat = Type1BtcWindowOpen(exit_ladder=ladder)
    actions = strat.on_event(_entry_fill(side="yes", count=10), _view())
    enters = [a for a in actions if isinstance(a, EnterLimit)]
    cids = [e.client_order_id for e in enters]
    assert len(set(cids)) == 3, f"cids should be unique, got {cids}"
    # Each cid starts with the strategy prefix and ends with the kind tag.
    assert all(cid.startswith("t1-KXBTC-") for cid in cids)
    assert all("-exit-" in cid for cid in cids)


def test_ladder_sum_of_leg_counts_equals_fill_count() -> None:
    """Conservation property: across odd fill sizes the ladder doesn't lose
    or duplicate contracts."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    for fill_count in (1, 2, 3, 7, 13, 17, 100):
        strat = Type1BtcWindowOpen(exit_ladder=ladder)
        actions = strat.on_event(_entry_fill(side="yes", count=fill_count), _view())
        enters = [a for a in actions if isinstance(a, EnterLimit)]
        # Counts on emitted orders should equal fill_count (no hold-to-resolution
        # legs in this ladder, so every contract is accounted for in a sell).
        assert sum(e.count for e in enters) == fill_count, (
            f"fill_count={fill_count} legs={[(e.price_cents, e.count) for e in enters]}"
        )


# -------------------- Sprint 4 Day 8 Step 6: regime guard ---------------------

# Reference epochs (UTC):
#   2026-05-14T14:00:00Z = 1778767200  (hour 14)
#   2026-05-14T15:00:00Z = 1778770800  (hour 15)
#   2026-05-14T21:00:00Z = 1778792400  (hour 21)
_TS_14_UTC = 1778767200.0
_TS_15_UTC = 1778770800.0
_TS_21_UTC = 1778792400.0


def test_no_forbidden_hours_means_no_regime_filter() -> None:
    """Default (None) preserves prior behavior — no entries are skipped for hours."""
    strat = Type1BtcWindowOpen(target_exit_cents=100)
    view = _view(yes_bid=50, yes_ask=51, external_price=94_500.0, now=_TS_14_UTC)
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    assert isinstance(actions[0], EnterLimit)
    assert strat.decision_count == 1


def test_forbidden_utc_hour_skips_entry() -> None:
    """A WindowOpen whose UTC hour is in the forbidden set returns
    NoOp("regime_forbidden_hour")."""
    strat = Type1BtcWindowOpen(
        target_exit_cents=100,
        forbidden_utc_hours=frozenset({14}),
    )
    view = _view(
        yes_bid=50, yes_ask=51, external_price=94_500.0,
        now=_TS_14_UTC,  # hour 14
    )
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "regime_forbidden_hour" in actions[0].reason
    assert "utc_hour=14" in actions[0].reason
    assert strat.skip_count == 1
    assert strat.decision_count == 0


def test_allowed_hour_proceeds_with_guard_active() -> None:
    """When forbidden_utc_hours is set but the current hour is not in it,
    the strategy continues to its normal gates."""
    strat = Type1BtcWindowOpen(
        target_exit_cents=100,
        forbidden_utc_hours=frozenset({14, 21}),
    )
    view = _view(
        yes_bid=50, yes_ask=51, external_price=94_500.0,
        now=_TS_15_UTC,  # hour 15 — not in {14, 21}
    )
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    assert isinstance(actions[0], EnterLimit)
    assert strat.decision_count == 1


def test_forbidden_hour_guard_runs_before_other_gates() -> None:
    """The regime guard should fire even if the strategy would have rejected
    on margin/spread/etc grounds. Tests that the skip is attributed to the
    guard, not to a downstream gate."""
    strat = Type1BtcWindowOpen(
        target_exit_cents=100,
        min_external_margin_pct=0.005,
        forbidden_utc_hours=frozenset({21}),
    )
    # External right at strike (margin = 0%) AND hour 21 (forbidden).
    # Without the guard this would skip with "external_too_close_to_threshold".
    view = _view(
        yes_bid=50, yes_ask=51, external_price=THRESHOLD,
        now=_TS_21_UTC,
    )
    actions = strat.on_event(_open(), view)
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "regime_forbidden_hour" in actions[0].reason


def test_forbidden_hour_rejects_out_of_range_values() -> None:
    """0..23 only — values outside that range should error at construction."""
    with pytest.raises(ValueError, match=r"0\.\.23"):
        Type1BtcWindowOpen(forbidden_utc_hours=frozenset({24}))
    with pytest.raises(ValueError, match=r"0\.\.23"):
        Type1BtcWindowOpen(forbidden_utc_hours=frozenset({-1}))


def test_forbidden_hours_with_multiple_hours_all_skip() -> None:
    """All hours in the set should be filtered, not just the first."""
    strat = Type1BtcWindowOpen(
        target_exit_cents=100,
        forbidden_utc_hours=frozenset({14, 21}),
    )
    for ts in (_TS_14_UTC, _TS_21_UTC):
        view = _view(
            yes_bid=50, yes_ask=51, external_price=94_500.0, now=ts,
        )
        actions = strat.on_event(_open(), view)
        assert isinstance(actions[0], NoOp)
        assert "regime_forbidden_hour" in actions[0].reason
