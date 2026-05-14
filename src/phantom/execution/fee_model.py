"""Kalshi per-contract fee model.

Kalshi's published fee schedule is roughly `7 * P * (1-P)` cents per
contract per leg, where P is the fill price as a fraction (0.01..0.99).
Fees peak near 50c (where P*(1-P) maxes at 0.25 -> ~1.75c per contract)
and approach the floor near 1c and 99c.

This replaces the `DEFAULT_FEE_CENTS = 4.0` flat-fee placeholder used
by `phantom.strategy.breakeven` during Sprint 2 Days 1-5. Day 8's sweep
will exercise this against real historical trade data.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class KalshiFeeModel:
    """Per-contract fee = max(min_fee_cents, coefficient * P * (1-P)) where P = price/100.

    Defaults approximate Kalshi's basic-tier schedule. Tier upgrades or
    schedule changes mean these should be revisited; the model is
    intentionally configurable so a sweep can fit it from data.
    """
    coefficient: float = 7.0
    min_fee_cents: float = 0.01

    def __post_init__(self) -> None:
        if self.coefficient < 0:
            raise ValueError(f"coefficient must be >= 0, got {self.coefficient}")
        if self.min_fee_cents < 0:
            raise ValueError(f"min_fee_cents must be >= 0, got {self.min_fee_cents}")

    def per_contract_cents(self, price_cents: int) -> float:
        """Fee for one contract at the given fill price."""
        if not 1 <= price_cents <= 99:
            raise ValueError(f"price_cents must be in 1..99, got {price_cents}")
        p = price_cents / 100.0
        raw = self.coefficient * p * (1.0 - p)
        return max(self.min_fee_cents, raw)

    def for_trade(self, price_cents: int, count: int) -> float:
        """Total fee for filling `count` contracts at `price_cents`."""
        if count < 0:
            raise ValueError(f"count must be >= 0, got {count}")
        return self.per_contract_cents(price_cents) * count

    def round_trip_per_contract(
        self, entry_price_cents: int, exit_price_cents: int,
    ) -> float:
        """Total entry+exit fee for one contract.

        For positions held to resolution, set `exit_price_cents=100` for
        wins (you receive 100c) and `exit_price_cents=0` is invalid —
        losing positions are simply abandoned, not "filled" at 0c, so
        only the entry fee applies.
        """
        if not 1 <= exit_price_cents <= 100:
            raise ValueError(f"exit_price_cents must be in 1..100, got {exit_price_cents}")
        entry_fee = self.per_contract_cents(entry_price_cents)
        # At resolution (exit=100), there's no "sell" fill — the contract
        # is redeemed via the smart contract / settlement, no second fee.
        if exit_price_cents == 100:
            return entry_fee
        exit_fee = self.per_contract_cents(exit_price_cents)
        return entry_fee + exit_fee


DEFAULT_FEE_MODEL = KalshiFeeModel()
