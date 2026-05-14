from __future__ import annotations

import math

import pytest

from phantom.execution import DEFAULT_FEE_MODEL, KalshiFeeModel


def test_default_model_has_published_coefficient() -> None:
    """7c * P * (1-P) is Kalshi's documented schedule (basic tier)."""
    m = KalshiFeeModel()
    assert m.coefficient == 7.0
    assert m.min_fee_cents == 0.01


def test_fee_peaks_at_50_cents() -> None:
    """P=0.5 maximizes P*(1-P) = 0.25 -> ~1.75c per contract."""
    m = KalshiFeeModel()
    assert math.isclose(m.per_contract_cents(50), 7.0 * 0.5 * 0.5)


def test_fee_lower_at_edges() -> None:
    m = KalshiFeeModel()
    edge = m.per_contract_cents(5)
    peak = m.per_contract_cents(50)
    assert edge < peak


def test_fee_symmetric_around_50() -> None:
    m = KalshiFeeModel()
    assert math.isclose(m.per_contract_cents(30), m.per_contract_cents(70))
    assert math.isclose(m.per_contract_cents(10), m.per_contract_cents(90))


def test_fee_floor_at_min_fee() -> None:
    """Near edges, the formula gives near-zero — floor takes over."""
    m = KalshiFeeModel(coefficient=7.0, min_fee_cents=0.5)
    assert m.per_contract_cents(1) == 0.5
    assert m.per_contract_cents(99) == 0.5


def test_fee_rejects_invalid_price() -> None:
    m = KalshiFeeModel()
    with pytest.raises(ValueError, match="price_cents"):
        m.per_contract_cents(0)
    with pytest.raises(ValueError, match="price_cents"):
        m.per_contract_cents(100)


def test_fee_for_trade_scales_with_count() -> None:
    m = KalshiFeeModel()
    one = m.for_trade(50, 1)
    ten = m.for_trade(50, 10)
    assert math.isclose(ten, one * 10)


def test_fee_for_trade_zero_count_is_zero() -> None:
    m = KalshiFeeModel()
    assert m.for_trade(50, 0) == 0.0


def test_fee_for_trade_rejects_negative_count() -> None:
    m = KalshiFeeModel()
    with pytest.raises(ValueError, match="count"):
        m.for_trade(50, -1)


def test_round_trip_skips_exit_fee_at_full_resolution() -> None:
    """Settlement at 100c is via redemption — no second fill fee."""
    m = KalshiFeeModel()
    entry_only = m.per_contract_cents(50)
    rt = m.round_trip_per_contract(50, 100)
    assert math.isclose(rt, entry_only)


def test_round_trip_adds_exit_fee_for_early_exit() -> None:
    m = KalshiFeeModel()
    rt = m.round_trip_per_contract(40, 70)
    expected = m.per_contract_cents(40) + m.per_contract_cents(70)
    assert math.isclose(rt, expected)


def test_round_trip_rejects_invalid_exit_price() -> None:
    m = KalshiFeeModel()
    with pytest.raises(ValueError, match="exit_price_cents"):
        m.round_trip_per_contract(50, 101)


def test_default_fee_model_is_a_kalshi_fee_model() -> None:
    assert isinstance(DEFAULT_FEE_MODEL, KalshiFeeModel)


def test_constructor_rejects_negative_coefficient() -> None:
    with pytest.raises(ValueError, match="coefficient"):
        KalshiFeeModel(coefficient=-1.0)


def test_constructor_rejects_negative_min_fee() -> None:
    with pytest.raises(ValueError, match="min_fee_cents"):
        KalshiFeeModel(min_fee_cents=-0.1)


def test_fee_model_is_frozen() -> None:
    m = KalshiFeeModel()
    with pytest.raises((AttributeError, Exception)):
        m.coefficient = 99.0  # type: ignore[misc]


@pytest.mark.parametrize("price_cents,expected_fee", [
    (10, 7.0 * 0.10 * 0.90),
    (25, 7.0 * 0.25 * 0.75),
    (50, 7.0 * 0.50 * 0.50),
    (75, 7.0 * 0.75 * 0.25),
    (90, 7.0 * 0.90 * 0.10),
])
def test_fee_curve_at_known_prices(price_cents: int, expected_fee: float) -> None:
    m = KalshiFeeModel()
    assert math.isclose(m.per_contract_cents(price_cents), expected_fee)
