"""Exit-ladder definitions for staggered scale-out exits.

Sprint 3 Day 6. The playbook's three-leg pattern: bought at e.g. $0.40,
scale out via three sell limits at $0.60 / $0.65 / $0.70 (or whatever
spacing the strategy decides). A leg priced at 100c is a "hold to
resolution" leg — the runner doesn't place an order; the position
resolves with the market.

Prices are in **position-equivalent cents** (the same scale Type 1's
`target_exit_cents` uses):
  - YES side: sell YES at leg.price_cents
  - NO side:  sell NO at (100 - leg.price_cents)

This matches the existing single-exit semantics so single-exit is a
degenerate one-leg ladder.

Contract-test safe: dataclasses + arithmetic only. No asyncio, no
phantom.kalshi.*, no time. The contract test in
`tests/test_strategy_no_forbidden_imports.py` enforces.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ExitLeg:
    """One leg of an exit ladder.

    `fraction` is the share of the entry-fill quantity to sell at this
    leg (in (0.0, 1.0]). `price_cents` is the position-equivalent sell
    price in 1..100. price_cents == 100 means "hold this leg to
    resolution" — no sell order placed.
    """
    fraction: float
    price_cents: int


@dataclass(frozen=True, slots=True)
class ExitLadder:
    """Ordered tuple of `ExitLeg`s.

    Construction validates:
      - at least one leg
      - every leg.fraction in (0.0, 1.0]
      - every leg.price_cents in 1..100
      - leg fractions sum to 1.0 (within 1e-6)

    The order of legs is preserved; `allocate()` apportions contracts
    using the largest-remainder method so leg-count sums equal the
    requested total exactly (no contracts lost or duplicated to
    rounding).
    """
    legs: tuple[ExitLeg, ...]

    def __post_init__(self) -> None:
        if not self.legs:
            raise ValueError("ExitLadder must have at least one leg")
        for i, leg in enumerate(self.legs):
            if not 0.0 < leg.fraction <= 1.0:
                raise ValueError(
                    f"leg[{i}].fraction must be in (0, 1], got {leg.fraction}"
                )
            if not 1 <= leg.price_cents <= 100:
                raise ValueError(
                    f"leg[{i}].price_cents must be in 1..100, got {leg.price_cents}"
                )
        total = sum(leg.fraction for leg in self.legs)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f"leg fractions must sum to 1.0, got {total}"
            )

    def allocate(self, total_count: int) -> tuple[int, ...]:
        """Apportion `total_count` contracts across legs.

        Uses the largest-remainder method:
          1. Floor each leg's `fraction * total_count`.
          2. Distribute the remaining (total - sum_of_floors) units to
             legs with the largest fractional remainders, ties broken
             by leg order.

        Returns one count per leg, in leg order; sum equals total_count
        exactly. Raises ValueError if total_count < 1.
        """
        if total_count < 1:
            raise ValueError(f"total_count must be >=1, got {total_count}")
        raw = [leg.fraction * total_count for leg in self.legs]
        floors = [int(r) for r in raw]
        leftover = total_count - sum(floors)
        # Sort indices by (remainder DESC, original order ASC) so ties go
        # to the earlier leg.
        remainders_with_idx = [
            (r - f, i)
            for i, (r, f) in enumerate(zip(raw, floors, strict=True))
        ]
        remainders_with_idx.sort(key=lambda x: (-x[0], x[1]))
        counts = list(floors)
        for k in range(leftover):
            _, idx = remainders_with_idx[k]
            counts[idx] += 1
        return tuple(counts)


# Convenience factory for a common pattern. NOT exported by default —
# strategies should construct their own ladders explicitly.
def three_leg(
    fractions: tuple[float, float, float],
    prices: tuple[int, int, int],
) -> ExitLadder:
    """Build a 3-leg ladder from parallel tuples.

    Example: `three_leg((0.3, 0.3, 0.4), (60, 65, 70))` produces the
    playbook's `$0.60/$0.65/$0.70` pattern with 30/30/40 split.
    """
    f1, f2, f3 = fractions
    p1, p2, p3 = prices
    return ExitLadder(legs=(
        ExitLeg(fraction=f1, price_cents=p1),
        ExitLeg(fraction=f2, price_cents=p2),
        ExitLeg(fraction=f3, price_cents=p3),
    ))
