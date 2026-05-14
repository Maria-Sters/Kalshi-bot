from __future__ import annotations

import pytest

from phantom.strategy.breakeven import (
    DEFAULT_FEE_CENTS,
    expected_value_cents,
    kelly_fraction,
    required_win_rate,
)

# -------------------- required_win_rate --------------------


def test_default_fee_is_4_cents() -> None:
    """Documented assumption; if this changes, downstream math must follow."""
    assert DEFAULT_FEE_CENTS == 4.0


def test_required_wr_at_50c_with_full_resolution() -> None:
    """50c entry, 100c target, 4c fees -> need ~52% WR (50/96)."""
    wr = required_win_rate(50, target_cents=100, fee_cents=4.0)
    assert abs(wr - (50.0 / 96.0)) < 1e-9
    assert 0.52 < wr < 0.53


def test_required_wr_playbook_57c_example() -> None:
    """Playbook: entering at 57c needs ~57% WR (with fees it's actually higher)."""
    wr_zero_fee = required_win_rate(57, target_cents=100, fee_cents=0.0)
    assert abs(wr_zero_fee - 0.57) < 1e-9


def test_required_wr_zero_fee_equals_entry_over_target() -> None:
    for entry in (10, 25, 50, 75, 90):
        wr = required_win_rate(entry, target_cents=100, fee_cents=0.0)
        assert abs(wr - entry / 100) < 1e-9


def test_required_wr_below_85c_cap_is_under_one() -> None:
    """The 85c-cap rule from the playbook: never bet near-certainty."""
    wr = required_win_rate(85, target_cents=100, fee_cents=4.0)
    assert wr < 1.0
    # ...but 86c with 4c fees needs WR > 86/96 ≈ 89.6% to break even.
    wr_86 = required_win_rate(86, target_cents=100, fee_cents=4.0)
    assert wr_86 > 0.89


def test_required_wr_fees_eating_target_returns_inf() -> None:
    """If fees >= target, breakeven is impossible at any WR."""
    assert required_win_rate(50, target_cents=10, fee_cents=10.0) == float("inf")


def test_required_wr_for_partial_exit_target() -> None:
    """Scale-out exits don't pay 100c — target=60c means smaller breakeven WR... wait, no.

    Entering at 40c with target 60c: payoff per win = 60-40-fee = 16c; loss per loss = 40c.
    WR = 40/(60-4) = 40/56 ≈ 71%. Tougher than full-resolution! Because losses are still
    the full entry cost.
    """
    wr = required_win_rate(40, target_cents=60, fee_cents=4.0)
    assert abs(wr - 40.0 / 56.0) < 1e-9


def test_required_wr_rejects_invalid_entry() -> None:
    with pytest.raises(ValueError, match="entry_cents"):
        required_win_rate(0)
    with pytest.raises(ValueError, match="entry_cents"):
        required_win_rate(100)


def test_required_wr_rejects_invalid_target() -> None:
    with pytest.raises(ValueError, match="target_cents"):
        required_win_rate(50, target_cents=0)
    with pytest.raises(ValueError, match="target_cents"):
        required_win_rate(50, target_cents=101)


# -------------------- expected_value_cents --------------------


def test_ev_zero_at_required_wr() -> None:
    """At exactly the required WR, EV is approximately zero."""
    wr = required_win_rate(50, target_cents=100, fee_cents=4.0)
    ev = expected_value_cents(50, wr, target_cents=100, fee_cents=4.0)
    assert abs(ev) < 1e-9


def test_ev_positive_above_required_wr() -> None:
    wr = required_win_rate(50, target_cents=100, fee_cents=4.0)
    ev = expected_value_cents(50, wr + 0.05, target_cents=100, fee_cents=4.0)
    assert ev > 0


def test_ev_negative_below_required_wr() -> None:
    wr = required_win_rate(50, target_cents=100, fee_cents=4.0)
    ev = expected_value_cents(50, wr - 0.05, target_cents=100, fee_cents=4.0)
    assert ev < 0


def test_ev_at_perfect_win_rate() -> None:
    """100% wins: EV = target - entry - fee."""
    ev = expected_value_cents(50, 1.0, target_cents=100, fee_cents=4.0)
    assert ev == 100.0 - 50.0 - 4.0


def test_ev_at_zero_win_rate() -> None:
    """0% wins: EV = -entry."""
    ev = expected_value_cents(50, 0.0)
    assert ev == -50.0


def test_ev_rejects_invalid_win_rate() -> None:
    with pytest.raises(ValueError, match="win_rate"):
        expected_value_cents(50, -0.1)
    with pytest.raises(ValueError, match="win_rate"):
        expected_value_cents(50, 1.1)


# -------------------- kelly_fraction --------------------


def test_kelly_zero_when_ev_non_positive() -> None:
    """At required WR, EV=0 and Kelly should not bet (modulo float epsilon)."""
    wr = required_win_rate(50, target_cents=100, fee_cents=4.0)
    f = kelly_fraction(50, wr, target_cents=100, fee_cents=4.0)
    # IEEE-754 round-trip through (entry/(target-fee)) and back yields a
    # tiny positive Kelly (~1e-16) rather than exactly 0.0. Tolerate.
    assert f < 1e-9


def test_kelly_positive_with_clear_edge() -> None:
    """80% WR at 50c entry should size meaningfully."""
    f = kelly_fraction(50, 0.80, target_cents=100, fee_cents=4.0)
    assert 0.0 < f <= 1.0
    # With huge edge it's a substantial fraction — not zero, not 1.
    assert f > 0.3


def test_kelly_capped_at_one() -> None:
    """Even with 99.9% certainty, Kelly should cap at 1.0 (the entire bankroll)."""
    f = kelly_fraction(50, 0.999, target_cents=100, fee_cents=4.0)
    assert f <= 1.0


def test_kelly_zero_when_payoff_non_positive() -> None:
    """Fees larger than payoff window -> never bet."""
    f = kelly_fraction(50, 0.99, target_cents=50, fee_cents=10.0)  # target == entry
    assert f == 0.0


@pytest.mark.parametrize("wr", [0.0, 0.3, 0.5])
def test_kelly_zero_when_below_required_wr(wr: float) -> None:
    """No edge -> no bet."""
    f = kelly_fraction(50, wr, target_cents=100, fee_cents=4.0)
    assert f == 0.0
