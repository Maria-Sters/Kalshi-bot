"""Sprint 3 Day 6 — ExitLeg + ExitLadder shape, validation, and allocate.

Pure dataclass + arithmetic tests; no strategy or harness involvement.
Type 1 integration lives in `tests/test_strategy_type1.py`.
"""
from __future__ import annotations

import pytest

from phantom.strategy import ExitLadder, ExitLeg, three_leg

# -------------------- ExitLeg construction --------------------

def test_exit_leg_holds_fraction_and_price() -> None:
    leg = ExitLeg(fraction=0.3, price_cents=60)
    assert leg.fraction == 0.3
    assert leg.price_cents == 60


# -------------------- ExitLadder validation --------------------

def test_ladder_rejects_empty_legs() -> None:
    with pytest.raises(ValueError, match="at least one leg"):
        ExitLadder(legs=())


def test_ladder_rejects_zero_fraction() -> None:
    with pytest.raises(ValueError, match="fraction"):
        ExitLadder(legs=(
            ExitLeg(fraction=0.0, price_cents=60),
            ExitLeg(fraction=1.0, price_cents=70),
        ))


def test_ladder_rejects_negative_fraction() -> None:
    with pytest.raises(ValueError, match="fraction"):
        ExitLadder(legs=(
            ExitLeg(fraction=-0.1, price_cents=60),
            ExitLeg(fraction=1.1, price_cents=70),
        ))


def test_ladder_rejects_fraction_above_one() -> None:
    with pytest.raises(ValueError, match="fraction"):
        ExitLadder(legs=(
            ExitLeg(fraction=1.5, price_cents=60),
        ))


def test_ladder_rejects_price_below_one() -> None:
    with pytest.raises(ValueError, match="price_cents"):
        ExitLadder(legs=(
            ExitLeg(fraction=1.0, price_cents=0),
        ))


def test_ladder_rejects_price_above_hundred() -> None:
    with pytest.raises(ValueError, match="price_cents"):
        ExitLadder(legs=(
            ExitLeg(fraction=1.0, price_cents=101),
        ))


def test_ladder_accepts_price_at_hundred() -> None:
    """100c is the hold-to-resolution price; must be allowed."""
    ladder = ExitLadder(legs=(ExitLeg(fraction=1.0, price_cents=100),))
    assert ladder.legs[0].price_cents == 100


def test_ladder_rejects_fractions_not_summing_to_one() -> None:
    with pytest.raises(ValueError, match="sum"):
        ExitLadder(legs=(
            ExitLeg(fraction=0.3, price_cents=60),
            ExitLeg(fraction=0.3, price_cents=65),
            ExitLeg(fraction=0.3, price_cents=70),  # sum = 0.9
        ))


def test_ladder_accepts_fractions_summing_to_one_within_tolerance() -> None:
    """0.1 + 0.2 + 0.3 + 0.4 underflows float to ~1.0 ± 1e-16; must pass."""
    ladder = ExitLadder(legs=(
        ExitLeg(fraction=0.1, price_cents=55),
        ExitLeg(fraction=0.2, price_cents=60),
        ExitLeg(fraction=0.3, price_cents=65),
        ExitLeg(fraction=0.4, price_cents=70),
    ))
    assert len(ladder.legs) == 4


def test_single_leg_full_fraction_is_a_valid_ladder() -> None:
    """A 1-leg ladder is equivalent to single-exit. Must work."""
    ladder = ExitLadder(legs=(ExitLeg(fraction=1.0, price_cents=75),))
    assert ladder.allocate(10) == (10,)


# -------------------- allocate() --------------------

def test_allocate_clean_division() -> None:
    """30/30/40 of 10 contracts = 3/3/4."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    assert ladder.allocate(10) == (3, 3, 4)


def test_allocate_largest_remainder_method() -> None:
    """7 contracts split 33/33/33 → floors are 2/2/2, remainder=1 goes to leg 0."""
    ladder = three_leg((1 / 3, 1 / 3, 1 / 3), (60, 65, 70))
    counts = ladder.allocate(7)
    assert sum(counts) == 7
    # All legs are tied on remainder ≈ 0.333; ties broken by leg order, so
    # the extra contract lands in leg 0.
    assert counts == (3, 2, 2)


def test_allocate_sum_always_equals_total() -> None:
    """For a range of totals, sum of leg counts must always equal total."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    for total in (1, 2, 3, 7, 10, 17, 100, 1_000):
        counts = ladder.allocate(total)
        assert sum(counts) == total, f"total={total} produced counts={counts}"


def test_allocate_uneven_fractions_with_total_one() -> None:
    """A single contract with 30/30/40 fractions: floors all zero;
    remainders are 0.30/0.30/0.40; largest is leg 2."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    assert ladder.allocate(1) == (0, 0, 1)


def test_allocate_two_contracts_30_30_40() -> None:
    """Floors: 0/0/0; raw: 0.6/0.6/0.8; remainders rank leg2 > leg0 = leg1.
    leftover=2 fills leg2 then leg0 (tie broken by order)."""
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    counts = ladder.allocate(2)
    assert sum(counts) == 2
    assert counts == (1, 0, 1)


def test_allocate_rejects_zero_or_negative_total() -> None:
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    with pytest.raises(ValueError, match=">=1"):
        ladder.allocate(0)
    with pytest.raises(ValueError, match=">=1"):
        ladder.allocate(-3)


def test_allocate_preserves_leg_order() -> None:
    """Returned counts align with input leg order."""
    legs = (
        ExitLeg(fraction=0.1, price_cents=55),
        ExitLeg(fraction=0.5, price_cents=70),
        ExitLeg(fraction=0.4, price_cents=85),
    )
    ladder = ExitLadder(legs=legs)
    counts = ladder.allocate(100)
    # Largest fraction is leg 1; its count should be the largest.
    assert counts[1] >= counts[0]
    assert counts[1] >= counts[2]
    assert sum(counts) == 100


# -------------------- three_leg factory --------------------

def test_three_leg_builds_three_leg_ladder() -> None:
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    assert len(ladder.legs) == 3
    assert ladder.legs[0] == ExitLeg(fraction=0.3, price_cents=60)
    assert ladder.legs[1] == ExitLeg(fraction=0.3, price_cents=65)
    assert ladder.legs[2] == ExitLeg(fraction=0.4, price_cents=70)


def test_three_leg_rejects_bad_inputs_via_ladder_validation() -> None:
    """three_leg delegates validation to ExitLadder.__post_init__."""
    with pytest.raises(ValueError, match="sum"):
        three_leg((0.5, 0.3, 0.5), (60, 65, 70))
