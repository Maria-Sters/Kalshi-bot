from __future__ import annotations

from datetime import UTC, datetime

import pytest

from phantom.execution import RiskDecision, RiskValidator, RiskViolation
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


# -------------------- Sprint 4 Day 7 (c): enforcement --------------------

def _enter_buy(
    *, price: int = 60, count: int = 10, action: str = "buy", cid: str = "cid-1",
) -> EnterLimit:
    return EnterLimit(
        market_ticker="KXBTC-T",
        side="yes",
        price_cents=price,
        count=count,
        client_order_id=cid,
        action=action,  # type: ignore[arg-type]
    )


# -------------------- max_position_usd --------------------

def test_validator_rejects_entry_above_max_position_usd() -> None:
    v = RiskValidator(max_position_usd=10.0, max_daily_loss_usd=1000.0)
    decision = v.validate(_enter_buy(price=70, count=20))  # $14 exposure > $10
    assert decision.allow is False
    assert len(decision.violations) == 1
    assert decision.violations[0].code == "risk_max_position_usd"
    assert "14.00" in decision.violations[0].detail
    assert "10.00" in decision.violations[0].detail


def test_validator_position_cap_boundary_allows_at_cap_rejects_just_over() -> None:
    """Exposure exactly == cap is allowed; one cent over is rejected."""
    v = RiskValidator(max_position_usd=5.0, max_daily_loss_usd=1000.0)
    # 50c * 10 = 500c = $5.00 — at the cap, allowed.
    assert v.validate(_enter_buy(price=50, count=10)).allow is True
    # 51c * 10 = 510c = $5.10 — just over, rejected.
    assert v.validate(_enter_buy(price=51, count=10)).allow is False


# -------------------- max_daily_loss_usd --------------------

def test_validator_rejects_entry_after_daily_loss_cap_hit() -> None:
    v = RiskValidator(max_position_usd=1000.0, max_daily_loss_usd=5.0)
    v.record_loss_cents(600)  # $6 of realized loss exceeds the $5 cap
    decision = v.validate(_enter_buy(price=10, count=10))  # only $1 exposure
    assert decision.allow is False
    assert decision.violations[0].code == "risk_max_daily_loss"


def test_validator_daily_loss_cap_boundary_allows_below_rejects_at() -> None:
    v = RiskValidator(max_position_usd=1000.0, max_daily_loss_usd=5.0)
    v.record_loss_cents(499)  # $4.99 — under cap
    assert v.validate(_enter_buy(price=10, count=10)).allow is True
    v.record_loss_cents(1)    # $5.00 — meets cap, rejects
    assert v.validate(_enter_buy(price=10, count=10)).allow is False


def test_record_loss_cents_negative_reduces_daily_total() -> None:
    """Wins (negative cents) reduce the running daily loss."""
    v = RiskValidator(max_position_usd=1000.0, max_daily_loss_usd=5.0)
    v.record_loss_cents(700)   # $7 loss
    assert v.daily_realized_loss_cents == 700
    v.record_loss_cents(-300)  # $3 win → net $4 loss
    assert v.daily_realized_loss_cents == 400
    # Net is now under the $5 cap — entry should pass again.
    assert v.validate(_enter_buy(price=10, count=10)).allow is True


# -------------------- UTC rollover --------------------

def test_validator_resets_daily_loss_on_utc_rollover() -> None:
    """When UTC date advances, the running loss counter resets."""
    t0 = datetime(2026, 5, 14, 12, 0, 0, tzinfo=UTC).timestamp()
    now = [t0]
    v = RiskValidator(
        max_position_usd=1000.0, max_daily_loss_usd=5.0,
        clock=lambda: now[0],
    )
    v.record_loss_cents(800)
    assert v.daily_realized_loss_cents == 800
    # Same day, still over cap.
    assert v.validate(_enter_buy(price=10, count=10)).allow is False

    # Advance to next UTC day.
    now[0] = datetime(2026, 5, 15, 12, 0, 0, tzinfo=UTC).timestamp()
    assert v.daily_realized_loss_cents == 0       # property triggers rollover
    assert v.validate(_enter_buy(price=10, count=10)).allow is True


def test_validator_rollover_during_record_loss() -> None:
    """Crossing midnight inside record_loss bins the new loss to the new day."""
    t0 = datetime(2026, 5, 14, 23, 30, 0, tzinfo=UTC).timestamp()
    now = [t0]
    v = RiskValidator(
        max_position_usd=1000.0, max_daily_loss_usd=5.0,
        clock=lambda: now[0],
    )
    v.record_loss_cents(400)  # $4 on day 1
    assert v.daily_realized_loss_cents == 400

    # Cross midnight, then record another $4. Rollover fires first,
    # so the new loss starts a fresh day's counter.
    now[0] = datetime(2026, 5, 15, 0, 5, 0, tzinfo=UTC).timestamp()
    v.record_loss_cents(400)
    assert v.daily_realized_loss_cents == 400  # not 800


# -------------------- apply() and NoOp emission --------------------

def test_apply_returns_original_action_on_allow() -> None:
    v = RiskValidator(max_position_usd=1000.0, max_daily_loss_usd=1000.0)
    action = _enter_buy(price=50, count=5)
    result = v.apply(action)
    assert result is action  # exact same instance returned, not a copy


def test_apply_returns_noop_with_risk_reason_on_size_reject() -> None:
    v = RiskValidator(max_position_usd=1.0, max_daily_loss_usd=1000.0)
    result = v.apply(_enter_buy(price=70, count=20))  # $14 exposure > $1
    assert isinstance(result, NoOp)
    assert result.reason == "risk_max_position_usd"


def test_apply_returns_noop_with_combined_reasons_on_multiple_violations() -> None:
    """Both caps tripped at once → reasons concatenated with '+'."""
    v = RiskValidator(max_position_usd=1.0, max_daily_loss_usd=5.0)
    v.record_loss_cents(600)  # exceed daily loss cap
    result = v.apply(_enter_buy(price=70, count=20))  # also over size cap
    assert isinstance(result, NoOp)
    assert result.reason == "risk_max_position_usd+risk_max_daily_loss"


# -------------------- exemptions and pass-through --------------------

def test_validator_does_not_enforce_size_cap_on_sell_action() -> None:
    """Exit (action='sell') is exempt from the per-entry size cap."""
    v = RiskValidator(max_position_usd=1.0, max_daily_loss_usd=1000.0)
    decision = v.validate(_enter_buy(price=70, count=20, action="sell"))
    assert decision.allow is True


def test_apply_passes_through_non_enter_actions_when_caps_tripped() -> None:
    """CancelOrder/ReplaceOrder/NoOp are always allowed, even with caps tripped."""
    v = RiskValidator(max_position_usd=1.0, max_daily_loss_usd=0.0)
    v.record_loss_cents(10_000)  # way over the (already-zero) cap
    for action in (
        CancelOrder(order_id="ord-x"),
        ReplaceOrder(order_id="ord-y", new_price_cents=50, new_count=3),
        NoOp(reason="strategy_skipped"),
    ):
        assert v.apply(action) is action


# -------------------- contract --------------------

def test_risk_violation_is_frozen() -> None:
    v = RiskViolation(code="x", detail="y")
    with pytest.raises(AttributeError):
        v.code = "z"  # type: ignore[misc]
