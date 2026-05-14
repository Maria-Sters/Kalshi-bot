"""Execution-side guards and adapters.

The risk validator inspects each `Action` emitted by a strategy before
it reaches the order placer. Today (Sprint 2 Day 1-2) it's a pass-
through stub — wired in so the seam exists, but enforces nothing. By
Sprint 5 it gates daily-loss / max-position / max-entry-price / spread-
tolerance limits using the same `breakeven` math the strategies use.
"""
from phantom.execution.risk_validator import (
    RiskDecision,
    RiskValidator,
    RiskViolation,
)

__all__ = ["RiskDecision", "RiskValidator", "RiskViolation"]
