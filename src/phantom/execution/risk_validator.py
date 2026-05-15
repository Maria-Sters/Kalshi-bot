"""RiskValidator.

Architect directive: scaffold this from day one as a pass-through, then
promote limits to real enforcement as the strategy gains a track record.

Sprint 4 Day 7 (c) wires the first two enforcements:
  - max_position_usd: cap dollar exposure of a single entry
    (rejects EnterLimit(action="buy") with count * price_cents over cap).
  - max_daily_loss_usd: stop opening new positions once accumulated
    realized loss since UTC midnight exceeds the cap.

Remaining limits stay stub-only and trigger no rejections:
  - max_concurrent_positions (needs position-state tracking)
  - max_spread_cents (needs book state from the caller)
  - max_entry_price_cents (single-line wire-up, deferred)

Promote them with the same pattern when needed.

The clock is injectable so tests can pin "now" to a deterministic
timestamp for the UTC rollover behavior.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from phantom.logging import get_logger
from phantom.strategy.actions import Action, EnterLimit, NoOp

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
    executes only ALLOWed actions (or routes rejections through `apply`
    to get a `NoOp(reason=...)` for the audit trail).
    """
    allow: bool
    violations: tuple[RiskViolation, ...] = ()


class RiskValidator:
    """Per-action risk limits + per-UTC-day realized-loss cap.

    Two enforcements wired today; the rest remain pass-through.

    State (`_daily_realized_loss_cents`, `_today_utc_date`) is mutated
    by `record_loss_cents`. Callers (backtest harness, live runner)
    compute realized PnL from fills and feed losses here; the validator
    just tracks the rolling daily total and resets at UTC midnight.
    """

    def __init__(
        self,
        *,
        max_entry_price_cents: int = 85,
        max_daily_loss_usd: float = 50.0,
        max_position_usd: float = 50.0,
        max_concurrent_positions: int = 5,
        max_spread_cents: int = 10,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_entry_price_cents = max_entry_price_cents
        self.max_daily_loss_usd = max_daily_loss_usd
        self.max_position_usd = max_position_usd
        self.max_concurrent_positions = max_concurrent_positions
        self.max_spread_cents = max_spread_cents
        self._clock = clock or time.time
        self._daily_realized_loss_cents: int = 0
        self._today_utc_date: str = self._utc_date_today()

    def _utc_date_today(self) -> str:
        return datetime.fromtimestamp(self._clock(), tz=UTC).strftime("%Y-%m-%d")

    def _maybe_rollover(self) -> None:
        today = self._utc_date_today()
        if today != self._today_utc_date:
            log.info(
                "risk_daily_rollover",
                prev_date=self._today_utc_date,
                new_date=today,
                prev_loss_cents=self._daily_realized_loss_cents,
            )
            self._today_utc_date = today
            self._daily_realized_loss_cents = 0

    @property
    def daily_realized_loss_cents(self) -> int:
        """Accumulated realized loss since UTC midnight (positive = loss)."""
        self._maybe_rollover()
        return self._daily_realized_loss_cents

    def record_loss_cents(self, cents: int) -> None:
        """Record realized PnL impact in cents (positive = loss, negative = win).

        Callers compute realized PnL from fills (entry cost - exit credit)
        and pass it here. The daily cap fires only when the running total
        crosses `max_daily_loss_usd` — wins reduce the total, losses
        increase it.
        """
        self._maybe_rollover()
        self._daily_realized_loss_cents += cents

    def validate(self, action: Action) -> RiskDecision:
        """Return the decision for `action`. Logs every call.

        Pure with respect to `action` (no side effects beyond the
        internal UTC rollover check and the log line).
        """
        self._maybe_rollover()
        violations: list[RiskViolation] = []
        if isinstance(action, EnterLimit) and action.action == "buy":
            exposure_cents = action.count * action.price_cents
            cap_cents = int(self.max_position_usd * 100)
            if exposure_cents > cap_cents:
                violations.append(RiskViolation(
                    code="risk_max_position_usd",
                    detail=(
                        f"entry exposure ${exposure_cents / 100:.2f} "
                        f"exceeds cap ${self.max_position_usd:.2f}"
                    ),
                ))
            daily_cap_cents = int(self.max_daily_loss_usd * 100)
            if self._daily_realized_loss_cents >= daily_cap_cents:
                violations.append(RiskViolation(
                    code="risk_max_daily_loss",
                    detail=(
                        f"daily realized loss "
                        f"${self._daily_realized_loss_cents / 100:.2f} "
                        f"meets/exceeds cap ${self.max_daily_loss_usd:.2f}"
                    ),
                ))
            log.info(
                "risk_validate_enter",
                market=action.market_ticker,
                side=action.side,
                price=action.price_cents,
                count=action.count,
                cid=action.client_order_id,
                allow=not violations,
                violations=[v.code for v in violations],
            )
        else:
            log.debug(
                "risk_validate_passthrough",
                action_type=type(action).__name__,
            )
        return RiskDecision(allow=not violations, violations=tuple(violations))

    def apply(self, action: Action) -> Action:
        """Return `action` if allowed; otherwise `NoOp(reason="risk_...")`.

        When multiple violations stack on one action, their codes are
        joined with `+` (e.g. `risk_max_position_usd+risk_max_daily_loss`)
        so the audit trail captures all rejection reasons in one place.
        """
        decision = self.validate(action)
        if decision.allow:
            return action
        reason = "+".join(v.code for v in decision.violations)
        return NoOp(reason=reason)
