"""Execution-side guards and adapters.

- `RiskValidator`: pass-through stub today; enforces limits by Sprint 5.
- `KalshiFeeModel`: per-contract fee curve; Day 6's replacement for the
  Sprint 2 Day 1-2 flat-fee placeholder.
"""
from phantom.execution.fee_model import DEFAULT_FEE_MODEL, KalshiFeeModel
from phantom.execution.risk_validator import (
    RiskDecision,
    RiskValidator,
    RiskViolation,
)

__all__ = [
    "DEFAULT_FEE_MODEL",
    "KalshiFeeModel",
    "RiskDecision",
    "RiskValidator",
    "RiskViolation",
]
