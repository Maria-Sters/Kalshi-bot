"""Tests for the range-bin implied-probability model."""
from __future__ import annotations

import math

import pytest

from phantom.strategy.bin_probability import (
    bin_implied_probability,
    edge_cents,
    threshold_implied_probability,
    time_to_close_years,
)

# -------------------- time_to_close_years --------------------


def test_time_to_close_years_zero() -> None:
    assert time_to_close_years(0) == 0.0
    assert time_to_close_years(-1) == 0.0


def test_time_to_close_years_15min() -> None:
    """15 minutes = 900 seconds; expressed as fraction of a year."""
    tau = time_to_close_years(900.0)
    # 900 / (365.25 * 86400) ~= 2.85e-5
    assert tau == pytest.approx(900.0 / (365.25 * 86400.0))


# -------------------- bin_implied_probability --------------------


def test_bin_prob_degenerate_at_settlement() -> None:
    """At seconds_to_close = 0, the probability is deterministic on spot."""
    # spot inside the bin -> 1.0
    p = bin_implied_probability(
        spot=86_100.0, floor=86_000.0, cap=86_250.0,
        seconds_to_close=0.0, annualized_vol=0.6,
    )
    assert p == 1.0
    # spot below floor -> 0.0
    p = bin_implied_probability(
        spot=85_900.0, floor=86_000.0, cap=86_250.0,
        seconds_to_close=0.0, annualized_vol=0.6,
    )
    assert p == 0.0
    # spot above cap (exclusive boundary)
    p = bin_implied_probability(
        spot=86_250.0, floor=86_000.0, cap=86_250.0,
        seconds_to_close=0.0, annualized_vol=0.6,
    )
    assert p == 0.0


def test_bin_prob_degenerate_at_zero_vol() -> None:
    """Zero vol = deterministic at current spot regardless of time."""
    p = bin_implied_probability(
        spot=86_100.0, floor=86_000.0, cap=86_250.0,
        seconds_to_close=600.0, annualized_vol=0.0,
    )
    assert p == 1.0


def test_bin_prob_degenerate_bin_returns_zero() -> None:
    """Cap <= floor is malformed."""
    p = bin_implied_probability(
        spot=86_100.0, floor=86_250.0, cap=86_000.0,
        seconds_to_close=600.0, annualized_vol=0.6,
    )
    assert p == 0.0


def test_bin_prob_non_positive_inputs_return_zero() -> None:
    """Log-normal undefined for non-positive prices."""
    for kwargs in [
        {"spot": 0.0, "floor": 86_000.0, "cap": 86_250.0},
        {"spot": 86_100.0, "floor": 0.0, "cap": 86_250.0},
        {"spot": 86_100.0, "floor": 86_000.0, "cap": 0.0},
        {"spot": -1.0, "floor": 86_000.0, "cap": 86_250.0},
    ]:
        p = bin_implied_probability(
            **kwargs, seconds_to_close=600.0, annualized_vol=0.6,
        )
        assert p == 0.0


def test_bin_prob_at_the_money_short_horizon() -> None:
    """For a tight bin straddling spot with 15min to close + 60% vol,
    probability should be modest but well above the 'far out' regime.

    Spot at 86,125 (midpoint of [86,000, 86,250]):
      - 15 min = 900s; tau = 900/(365.25*86400) ~ 2.85e-5
      - sigma*sqrt(tau) = 0.6 * sqrt(2.85e-5) ~ 0.00320
      - bin half-width in log-space: ln(86250/86125) ~ 0.00145
      - d_cap ~ 0.00145 / 0.00320 ~ 0.453
      - d_floor ~ -0.00145 / 0.00320 ~ -0.452
      - P = Phi(0.453) - Phi(-0.452) ~ 0.675 - 0.326 ~ 0.349
    """
    p = bin_implied_probability(
        spot=86_125.0, floor=86_000.0, cap=86_250.0,
        seconds_to_close=900.0, annualized_vol=0.6,
    )
    assert 0.30 < p < 0.40


def test_bin_prob_far_out_low_probability() -> None:
    """A bin far from spot should have a very small probability."""
    p = bin_implied_probability(
        spot=86_125.0, floor=90_000.0, cap=90_250.0,
        seconds_to_close=900.0, annualized_vol=0.6,
    )
    assert 0.0 <= p < 0.01


def test_bin_prob_sum_across_bins_approaches_one() -> None:
    """Non-overlapping bins covering a wide range should sum to ~1.0."""
    spot = 86_125.0
    # 200 bins of $250 width covering roughly [+/- 5 sigma around spot]
    # — actually [86,125 - 25,000, 86,125 + 25,000] = bin width 250.
    bins = []
    floor = 61_125.0
    for _ in range(200):
        bins.append((floor, floor + 250.0))
        floor += 250.0
    total = sum(
        bin_implied_probability(
            spot=spot, floor=lo, cap=hi,
            seconds_to_close=900.0, annualized_vol=0.6,
        )
        for lo, hi in bins
    )
    # Should be very close to 1.0 (tail mass beyond +/- 25,000 is
    # negligible for 60% annual vol over 15 minutes).
    assert 0.99 < total <= 1.0


# -------------------- threshold_implied_probability --------------------


def test_threshold_prob_above_degenerate() -> None:
    p = threshold_implied_probability(
        spot=86_100.0, threshold=86_000.0,
        seconds_to_close=0.0, annualized_vol=0.6, direction="above",
    )
    assert p == 1.0
    p = threshold_implied_probability(
        spot=86_100.0, threshold=87_000.0,
        seconds_to_close=0.0, annualized_vol=0.6, direction="above",
    )
    assert p == 0.0


def test_threshold_prob_at_the_money_15min() -> None:
    """At-the-money threshold should give ~50% probability."""
    p = threshold_implied_probability(
        spot=86_000.0, threshold=86_000.0,
        seconds_to_close=900.0, annualized_vol=0.6, direction="above",
    )
    # Slightly below 0.5 due to the -sigma^2/2 drift term
    assert 0.48 < p < 0.51


def test_threshold_prob_below_complement() -> None:
    """direction='below' is the complement of direction='above'."""
    p_above = threshold_implied_probability(
        spot=86_100.0, threshold=86_000.0,
        seconds_to_close=900.0, annualized_vol=0.6, direction="above",
    )
    p_below = threshold_implied_probability(
        spot=86_100.0, threshold=86_000.0,
        seconds_to_close=900.0, annualized_vol=0.6, direction="below",
    )
    assert math.isclose(p_above + p_below, 1.0, abs_tol=1e-9)


def test_threshold_prob_bad_direction_raises() -> None:
    with pytest.raises(ValueError, match="direction"):
        threshold_implied_probability(
            spot=86_100.0, threshold=86_000.0,
            seconds_to_close=900.0, annualized_vol=0.6,
            direction="sideways",
        )


# -------------------- edge_cents --------------------


def test_edge_cents_underpriced_market() -> None:
    """If implied=35% but market mid=25c, edge = +10c (buy YES)."""
    assert edge_cents(implied_probability=0.35, orderbook_mid_cents=25) == 10.0


def test_edge_cents_overpriced_market() -> None:
    """If implied=20% but market mid=30c, edge = -10c (sell YES)."""
    assert edge_cents(implied_probability=0.20, orderbook_mid_cents=30) == -10.0


def test_edge_cents_fair_value() -> None:
    """At fair value, edge = 0c."""
    assert edge_cents(implied_probability=0.30, orderbook_mid_cents=30) == 0.0
