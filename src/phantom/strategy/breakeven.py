"""Breakeven and expected-value math for binary outcome markets.

From the project owner's Polymarket playbook:
  - Entry at 57c needs >57% win rate just to break even.
  - +5c buffer covers fees (rough heuristic).
  - +10c gets you actually profitable.

This module makes those rules computable. Pure functions — strategies
call them inline to gate their own entry decisions. The `RiskValidator`
in execution/ uses the same functions to enforce limits at the order
boundary as a defense-in-depth backstop.

Assumes binary outcomes (Kalshi): winners pay 100c, losers pay 0c.
"""
from __future__ import annotations

# Conservative default — Kalshi fees are price-dependent and vary by tier,
# but ~4c is a reasonable assumption for mid-price entries on the basic
# tier. Strategies that care about exact fees should pass a fee_model
# (Sprint 2 Day 6 ships the real one).
DEFAULT_FEE_CENTS = 4.0


def required_win_rate(
    entry_cents: int,
    *,
    target_cents: int = 100,
    fee_cents: float = DEFAULT_FEE_CENTS,
) -> float:
    """Minimum win rate at which expected value is non-negative.

    Math: per trade, expected value = WR * (target - entry - fee) - (1-WR) * entry
    Setting EV=0 and solving: WR = entry / (target - fee)

    For full resolution (target=100), entering at 57c requires WR >= 57/96 ≈ 59.4%
    (close to the playbook's 57% "just to break even" with fees baked in).

    Args:
        entry_cents: price at which you'd enter (1..99).
        target_cents: price at which winning exits happen (100 for full
            resolution; less for early scale-out exits).
        fee_cents: round-trip fee in cents (entry fee + exit fee).

    Returns:
        Required win rate in [0, 1]. May exceed 1 if entry is mathematically
        impossible (e.g. entry > target - fee).
    """
    if not 1 <= entry_cents <= 99:
        raise ValueError(f"entry_cents must be in 1..99, got {entry_cents}")
    if not 1 <= target_cents <= 100:
        raise ValueError(f"target_cents must be in 1..100, got {target_cents}")
    denominator = target_cents - fee_cents
    if denominator <= 0:
        # Fees exceed target — impossible to break even at any WR.
        return float("inf")
    return entry_cents / denominator


def expected_value_cents(
    entry_cents: int,
    win_rate: float,
    *,
    target_cents: int = 100,
    fee_cents: float = DEFAULT_FEE_CENTS,
) -> float:
    """Expected value per contract in cents.

    Positive = profitable on average; negative = losing.

    Math: EV = WR * (target - entry - fee) - (1 - WR) * entry
        = WR * target - WR * fee - entry

    Args:
        entry_cents: entry price.
        win_rate: estimated probability of a winning exit (0..1).
        target_cents: exit price on wins.
        fee_cents: round-trip fee.
    """
    if not 1 <= entry_cents <= 99:
        raise ValueError(f"entry_cents must be in 1..99, got {entry_cents}")
    if not 0.0 <= win_rate <= 1.0:
        raise ValueError(f"win_rate must be in 0..1, got {win_rate}")
    return win_rate * target_cents - win_rate * fee_cents - entry_cents


def kelly_fraction(
    entry_cents: int,
    win_rate: float,
    *,
    target_cents: int = 100,
    fee_cents: float = DEFAULT_FEE_CENTS,
) -> float:
    """Kelly criterion sizing as a fraction of bankroll.

    Returns 0 if expected value is non-positive (don't bet). Capped at 1.0
    to avoid the runaway "bet everything on a sure thing" case (which is
    usually a model error, not a real edge).

    Math: f* = (p*b - q) / b
    where p = win_rate, q = 1-p, b = (target - entry - fee) / entry
    (b is the payoff ratio: dollars gained per dollar risked on a win).
    """
    if not 1 <= entry_cents <= 99:
        raise ValueError(f"entry_cents must be in 1..99, got {entry_cents}")
    if not 0.0 <= win_rate <= 1.0:
        raise ValueError(f"win_rate must be in 0..1, got {win_rate}")

    payoff = (target_cents - entry_cents - fee_cents) / entry_cents
    if payoff <= 0:
        return 0.0
    f_star = (win_rate * payoff - (1.0 - win_rate)) / payoff
    if f_star <= 0:
        return 0.0
    return min(f_star, 1.0)
