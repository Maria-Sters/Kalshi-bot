"""Implied probability for Kalshi range bins (Sprint 5 Day 7 Task 3).

The (b)+(c) alpha-source thesis: B-prefix range bins on Kalshi
should price at the market-implied probability that BTC settles
within the bin. If we can compute a BETTER implied probability
from external data (consensus Binance + Coinbase, realized vol),
we can find bins where the market's price disagrees with the
external-implied probability - and bet the disagreement.

Math (log-normal / GBM with zero risk-free rate):

    S_T = S_t * exp((r - sigma^2/2) * tau + sigma * sqrt(tau) * Z)
    where Z ~ N(0, 1)

    P(floor <= S_T < cap | S_t)
      = Phi((ln(cap/S_t) - (r - sigma^2/2)*tau) / (sigma * sqrt(tau)))
      - Phi((ln(floor/S_t) - (r - sigma^2/2)*tau) / (sigma * sqrt(tau)))

For short horizons (~15 min) and BTC's typical vol regime, the
risk-neutral drift (r - sigma^2/2) * tau is on the order of
1e-5, negligibly small for bins of $250 width. We use the
zero-drift form by default to keep the math transparent; callers
can supply a custom drift if they want to use risk-neutral pricing.

The Kalshi range-bin predicate is `floor <= S_T < cap` (floor-
inclusive, cap-exclusive). At settlement, BTC values that fall
exactly on a bin boundary go to the bin whose floor matches. The
implied probability uses the same convention.

Tests: tests/test_bin_probability.py (pure-math unit tests).
"""
from __future__ import annotations

import math

# Seconds in a calendar year (Julian: 365.25 days x 86400 s)
_SECONDS_PER_YEAR = 365.25 * 86400.0


def _norm_cdf(z: float) -> float:
    """Standard normal CDF via math.erf — avoids a scipy dependency."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def time_to_close_years(seconds_to_close: float) -> float:
    """Convert seconds-to-close into the tau used by log-normal pricing."""
    if seconds_to_close <= 0:
        return 0.0
    return seconds_to_close / _SECONDS_PER_YEAR


def bin_implied_probability(
    *,
    spot: float,
    floor: float,
    cap: float,
    seconds_to_close: float,
    annualized_vol: float,
    drift: float = 0.0,
) -> float:
    """Probability that BTC ends in [floor, cap) at the close.

    Args:
        spot: Current BTC price (S_t).
        floor: Bin floor (inclusive).
        cap: Bin cap (exclusive).
        seconds_to_close: Time remaining until market close, in seconds.
        annualized_vol: Annualized log-return volatility (e.g., 0.60 = 60%).
        drift: Annualized risk-neutral drift; defaults to 0 (zero-rate
            assumption — for 15-min horizons the drift correction is
            negligible).

    Returns:
        Probability in [0, 1]. Edge cases:
          - seconds_to_close <= 0: returns 1.0 if floor <= spot < cap
            else 0.0 (deterministic at settlement).
          - annualized_vol <= 0: same deterministic semantics.
          - cap <= floor: returns 0.0 (degenerate bin).
          - spot <= 0 or floor <= 0 or cap <= 0: returns 0.0
            (BTC prices are positive — log-normal undefined otherwise).

    The result is the CDF difference, so it's always in [0, 1] and
    the sum across non-overlapping bins covering [0, +inf) is 1.0.
    """
    if cap <= floor:
        return 0.0
    if spot <= 0 or floor <= 0 or cap <= 0:
        return 0.0
    if seconds_to_close <= 0 or annualized_vol <= 0:
        # Deterministic at settlement (or no time / no vol).
        return 1.0 if floor <= spot < cap else 0.0

    tau = time_to_close_years(seconds_to_close)
    sigma_sqrt_tau = annualized_vol * math.sqrt(tau)
    # Drift correction (negligible at 15-min horizons but kept explicit).
    mu_tau = (drift - 0.5 * annualized_vol * annualized_vol) * tau

    d_cap = (math.log(cap / spot) - mu_tau) / sigma_sqrt_tau
    d_floor = (math.log(floor / spot) - mu_tau) / sigma_sqrt_tau
    return _norm_cdf(d_cap) - _norm_cdf(d_floor)


def threshold_implied_probability(
    *,
    spot: float,
    threshold: float,
    seconds_to_close: float,
    annualized_vol: float,
    drift: float = 0.0,
    direction: str = "above",
) -> float:
    """Probability that BTC ends above/below `threshold` at close.

    Convenience function for T-prefix / KXBTC15M markets, which have
    a single threshold rather than a range. Equivalent to:
        - direction="above":  P(S_T > threshold)
        - direction="below":  P(S_T <= threshold)

    The "above" semantics match Kalshi's `greater_or_equal` predicate
    used by T-prefix (`floor_strike` is the threshold) and KXBTC15M
    (`floor_strike` is the BRTI anchor).
    """
    if direction not in ("above", "below"):
        raise ValueError(f"direction must be 'above' or 'below'; got {direction!r}")
    if spot <= 0 or threshold <= 0:
        return 0.0
    if seconds_to_close <= 0 or annualized_vol <= 0:
        # Deterministic settlement.
        if direction == "above":
            return 1.0 if spot > threshold else 0.0
        return 1.0 if spot <= threshold else 0.0

    tau = time_to_close_years(seconds_to_close)
    sigma_sqrt_tau = annualized_vol * math.sqrt(tau)
    mu_tau = (drift - 0.5 * annualized_vol * annualized_vol) * tau

    d = (math.log(threshold / spot) - mu_tau) / sigma_sqrt_tau
    p_below = _norm_cdf(d)
    return (1.0 - p_below) if direction == "above" else p_below


def edge_cents(
    *,
    implied_probability: float,
    orderbook_mid_cents: int,
) -> float:
    """Edge in cents: (implied_prob * 100) - orderbook_mid_cents.

    Positive value means the market underprices the bin vs the
    external-implied probability (BUY YES). Negative means the
    market overprices (SELL YES, i.e., BUY NO equivalent).

    Both inputs use Kalshi's cent unit so the result is directly
    comparable to spread + fee thresholds.
    """
    return implied_probability * 100.0 - orderbook_mid_cents
