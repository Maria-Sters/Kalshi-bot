from __future__ import annotations

from phantom.execution import RiskDecision, RiskValidator
from phantom.strategy import CancelOrder, EnterLimit, NoOp, ReplaceOrder


def test_validator_constructs_with_defaults() -> None:
    v = RiskValidator()
    assert v.max_entry_price_cents == 85
    assert v.max_daily_loss_usd == 50.0


def test_validator_constructs_with_custom_limits() -> None:
    v = RiskValidator(
        max_entry_price_cents=70,
        max_daily_loss_usd=100.0,
        max_position_usd=200.0,
        max_concurrent_positions=10,
        max_spread_cents=5,
    )
    assert v.max_entry_price_cents == 70
    assert v.max_daily_loss_usd == 100.0
    assert v.max_spread_cents == 5


def test_validator_allows_enter_limit_today() -> None:
    """Stub returns allow=True for every action today; tests document that."""
    v = RiskValidator()
    decision = v.validate(EnterLimit(
        market_ticker="M", side="yes", price_cents=50, count=1,
        client_order_id="c1",
    ))
    assert decision.allow is True
    assert decision.violations == ()


def test_validator_allows_cancel_today() -> None:
    v = RiskValidator()
    decision = v.validate(CancelOrder(order_id="o1"))
    assert decision.allow is True


def test_validator_allows_replace_today() -> None:
    v = RiskValidator()
    decision = v.validate(ReplaceOrder(order_id="o1", new_price_cents=55, new_count=1))
    assert decision.allow is True


def test_validator_allows_noop_today() -> None:
    v = RiskValidator()
    decision = v.validate(NoOp(reason="test"))
    assert decision.allow is True


def test_validator_allows_above_max_entry_today_but_logs_will_show_it() -> None:
    """Stub doesn't yet enforce; Sprint 5 will. Document the regression test now."""
    v = RiskValidator(max_entry_price_cents=85)
    decision = v.validate(EnterLimit(
        market_ticker="M", side="yes",
        price_cents=99,  # well above the cap
        count=1, client_order_id="c1",
    ))
    # Today: allow. By Sprint 5 this assert should flip; we'll know.
    assert decision.allow is True


def test_risk_decision_default_no_violations() -> None:
    d = RiskDecision(allow=True)
    assert d.violations == ()


def test_validator_methods_are_synchronous() -> None:
    """RiskValidator is sync (and intentionally so — runs in the event loop's call stack)."""
    import inspect
    assert not inspect.iscoroutinefunction(RiskValidator.validate)
