from __future__ import annotations

from phantom.strategy import ExternalSnapshot, MarketView, PositionView, TickSummary


def _view(**kwargs) -> MarketView:
    defaults = dict(
        market_ticker="KXBTC-X",
        yes_bid_cents=50,
        yes_ask_cents=51,
        window_open_at=0.0,
        window_close_at=3600.0,
        now=10.0,
        recent_kalshi_ticks=(),
        external=ExternalSnapshot(
            price=90000.0, ts=10.0, recent_prices=(89000.0, 90000.0),
        ),
        position=None,
    )
    defaults.update(kwargs)
    return MarketView(**defaults)


def test_tick_summary_mid_with_both_sides() -> None:
    t = TickSummary(ts=0.0, yes_bid_cents=49, yes_ask_cents=51)
    assert t.mid_cents == 50


def test_tick_summary_mid_with_one_side_missing() -> None:
    assert TickSummary(ts=0.0, yes_bid_cents=49, yes_ask_cents=None).mid_cents is None
    assert TickSummary(ts=0.0, yes_bid_cents=None, yes_ask_cents=51).mid_cents is None


def test_market_view_mid() -> None:
    v = _view(yes_bid_cents=50, yes_ask_cents=52)
    assert v.mid_cents == 51


def test_market_view_mid_none_when_one_side_missing() -> None:
    assert _view(yes_bid_cents=None).mid_cents is None


def test_market_view_spread() -> None:
    v = _view(yes_bid_cents=50, yes_ask_cents=53)
    assert v.spread_cents == 3


def test_market_view_seconds_to_close() -> None:
    v = _view(window_close_at=100.0, now=80.0)
    assert v.seconds_to_close == 20.0


def test_market_view_seconds_to_close_never_negative() -> None:
    v = _view(window_close_at=50.0, now=80.0)
    assert v.seconds_to_close == 0.0


def test_market_view_has_open_position_false_when_none() -> None:
    v = _view(position=None)
    assert v.has_open_position is False


def test_market_view_has_open_position_false_when_zero_count() -> None:
    """A position with count=0 (fully closed) should not register as open."""
    pos = PositionView(side="yes", entry_price_cents=40, count=0, entered_at=0.0,
                      target_exit_cents=None)
    v = _view(position=pos)
    assert v.has_open_position is False


def test_market_view_has_open_position_true_when_count_positive() -> None:
    pos = PositionView(side="yes", entry_price_cents=40, count=5, entered_at=0.0,
                      target_exit_cents=70)
    v = _view(position=pos)
    assert v.has_open_position is True


def test_external_snapshot_default_disagreement_zero() -> None:
    e = ExternalSnapshot(price=100.0, ts=0.0, recent_prices=())
    assert e.disagreement_bps == 0
    assert e.healthy is True


def test_external_snapshot_can_be_unhealthy_with_disagreement() -> None:
    e = ExternalSnapshot(
        price=100.0, ts=0.0, recent_prices=(99.0, 101.0),
        disagreement_bps=200, healthy=False,
    )
    assert not e.healthy
    assert e.disagreement_bps == 200
