"""RiskValidator stub.

Architect directive: scaffold this now, even as a pass-through, so the
seam exists from day one. Adding teeth later doesn't require refactoring
the strategy interface or the runner. Today it just logs every action
through; by Sprint 5 it enforces:
  - max_daily_loss_usd (per equity slice)
  - max_position_usd (per market)
  - max_concurrent_positions
  - max_entry_price_cents (e.g. 85 for BTC, never bet near-certainty)
  - spread_tolerance_cents (refuse to cross excessively wide spreads)
  - stale_quote_max_age_seconds
"""
from __future__ import annotations

from dataclasses import dataclass

from phantom.logging import get_logger
from phantom.strategy.actions import Action, EnterLimit

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RiskViolation:
    """One reason an action was blocked."""
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """The validator's verdict for one action.

    `allow=True` -> proceed. `allow=False` -> drop the action; reason
    captured in `violations`. Strategies emit; validator decides; runner
    executes only ALLOWed actions.
    """
    allow: bool
    violations: tuple[RiskViolation, ...] = ()


class RiskValidator:
    """Pass-through stub today. Real enforcement lands by Sprint 5.

    Construct with the limits you eventually want enforced; today they're
    accepted but not checked. The structured-log line per validate() call
    means we get baseline observability for free right now — when we
    later wire enforcement, the logs will already exist for comparison.
    """

    def __init__(
        self,
        *,
        max_entry_price_cents: int = 85,
        max_daily_loss_usd: float = 50.0,
        max_position_usd: float = 50.0,
        max_concurrent_positions: int = 5,
        max_spread_cents: int = 10,
    ) -> None:
        self.max_entry_price_cents = max_entry_price_cents
        self.max_daily_loss_usd = max_daily_loss_usd
        self.max_position_usd = max_position_usd
        self.max_concurrent_positions = max_concurrent_positions
        self.max_spread_cents = max_spread_cents

    def validate(self, action: Action) -> RiskDecision:
        """Return the decision; today always allow. Logs every call."""
        if isinstance(action, EnterLimit):
            log.info(
                "risk_validate_enter",
                market=action.market_ticker,
                side=action.side,
                price=action.price_cents,
                count=action.count,
                cid=action.client_order_id,
                # Today's stub: log the limits the validator would enforce
                # but don't reject. Comparing these logs to actual fills
                # over Sprint 3-4 will show whether the limits are right.
                limit_max_entry=self.max_entry_price_cents,
            )
        else:
            log.debug(
                "risk_validate_passthrough",
                action_type=type(action).__name__,
            )
        return RiskDecision(allow=True, violations=())
