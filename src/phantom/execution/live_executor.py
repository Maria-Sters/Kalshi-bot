"""Live order-placement guard for the B-prefix alpha strategy.

THE money path. Every other component is read-only or PAPER; this is the
single module that can send a real order to Kalshi's matching engine, so
it is built to be hard to fire by accident.

Four independent gates, checked in order. Every one must pass before
`place_order` is ever called:

  0. ARMED    — the caller must pass `is_live_armed=True` (the CLI
                `--live` flag). Default-off everywhere; a paper run can
                never reach this code with it set.
  1. VERDICT  — a persisted paper-validation artifact must exist and
                certify the paper session cleared the bar: `passed`,
                `settled_trades >= min`, `cap_weighted_return >= min`.
                **This file is written by a HUMAN operator** after
                reviewing `analyze_paper_session.py` — the bot never
                writes a `passed=True` verdict on its own.
  2. BREAKERS — live exchange state: account balance above a hard floor,
                daily realized loss below the cap. **Fails CLOSED** on any
                API error (an unknown balance is treated as unsafe).
  3. RISK     — the structural `RiskValidator` (max position, daily-loss,
                entry price) validates the concrete `EnterLimit`.

Only if 0-3 all pass does the order go out; any failure returns `None`
and logs the reason. This module is wired to no runner yet — it is
code-complete but unfireable until a verdict exists AND a caller arms it.
The paper session (`paper_trade_b_prefix.py`) must show PnL tracking the
backtest before a verdict is ever written.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from phantom.execution.risk_validator import RiskValidator
from phantom.kalshi.rest import Action, Balance, PlacedOrder, Side
from phantom.logging import get_logger
from phantom.strategy.actions import EnterLimit
from phantom.strategy.b_prefix_alpha import GateDecision

log = get_logger(__name__)

# Default verdict artifact location. The operator writes this file by hand
# (or via `write_verdict`) after the paper session clears the bar.
DEFAULT_VERDICT_PATH = Path("data/live/paper_validation_passed.json")
# Hard capital floor — refuse to trade if the account drops below $20.
DEFAULT_MIN_REQUIRED_BALANCE_CENTS = 2_000
# The verdict bar. `analyze_paper_session.py` says "proceed toward --live"
# when paper cap-weighted return >= 50% of the backtest's +0.209 and there
# are >= 30 settled trades; mirror both so the gate and the analyzer agree
# on what "tracks the backtest" means.
DEFAULT_MIN_SETTLED_TRADES = 30
DEFAULT_MIN_CAP_WEIGHTED_RETURN = 0.10


class OrderClient(Protocol):
    """The async subset of `KalshiREST` the guard depends on.

    A Protocol so the guard is trivially testable with a fake and never
    imports a live client by accident.
    """

    async def get_balance(self) -> Balance: ...

    async def place_order(
        self,
        ticker: str,
        side: Side,
        action: Action,
        count: int,
        price_cents: int,
        *,
        client_order_id: str | None = None,
    ) -> PlacedOrder: ...


@dataclass(frozen=True, slots=True)
class LiveOrderIntent:
    """A concrete, exchange-ready order.

    The translation from a `GateDecision` (which speaks buy_yes/sell_yes)
    into Kalshi's (side, action, price_cents) has already happened — see
    `order_intent_from_gate`. Entries are always `action="buy"`.
    """

    ticker: str
    side: Side  # "yes" | "no"
    action: Action  # "buy" | "sell"
    count: int
    price_cents: int  # limit price, 1..99
    client_order_id: str


def order_intent_from_gate(
    ticker: str,
    decision: GateDecision,
    *,
    count: int,
    client_order_id: str,
) -> LiveOrderIntent:
    """Translate a `GateDecision` into a Kalshi order intent.

    Mirrors `paper_trade_b_prefix.py` exactly so live and paper book the
    same position:
      - buy_yes  -> buy YES at the ask  (price = entry_price_cents)
      - sell_yes -> buy NO  at 100-bid  (price = 100 - entry_price_cents)
    Every position is thus a long contract bought at `price_cents` that
    redeems 100c iff its side wins.
    """
    if decision.side == "buy_yes":
        side: Side = "yes"
        price = decision.entry_price_cents
    else:
        side = "no"
        price = 100 - decision.entry_price_cents
    return LiveOrderIntent(
        ticker=ticker,
        side=side,
        action="buy",
        count=count,
        price_cents=price,
        client_order_id=client_order_id,
    )


@dataclass(frozen=True, slots=True)
class PaperValidationVerdict:
    """An operator's certification that the paper session cleared the bar.

    Persisted to JSON, read by `LiveExecutionGuard`. Written by a HUMAN
    after reviewing `analyze_paper_session.py` — never by an automated
    path. `passed=True` here is the affirmative human decision to risk
    real capital.
    """

    passed: bool
    settled_trades: int
    cap_weighted_return: float
    approved_by: str = ""
    approved_at: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "settled_trades": self.settled_trades,
            "cap_weighted_return": self.cap_weighted_return,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "note": self.note,
        }


def load_verdict(path: Path) -> PaperValidationVerdict | None:
    """Read a verdict artifact, or None if missing/unreadable/malformed.

    Defensive on purpose: any ambiguity reads as "no verdict" so the guard
    fails closed.
    """
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("verdict_unreadable", path=str(path), error=str(exc))
        return None
    if not isinstance(raw, dict):
        log.warning("verdict_not_an_object", path=str(path))
        return None
    try:
        return PaperValidationVerdict(
            passed=bool(raw["passed"]),
            settled_trades=int(raw["settled_trades"]),
            cap_weighted_return=float(raw["cap_weighted_return"]),
            approved_by=str(raw.get("approved_by", "")),
            approved_at=str(raw.get("approved_at", "")),
            note=str(raw.get("note", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("verdict_malformed", path=str(path), error=str(exc))
        return None


def write_verdict(path: Path, verdict: PaperValidationVerdict) -> None:
    """Persist a verdict to JSON.

    OPERATOR ACTION — call this deliberately after reviewing the analyzer.
    Nothing in the automated trading path calls it; it exists so the
    operator (and tests) can stamp an approval explicitly.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(verdict.to_dict(), indent=2), encoding="utf-8")


class LiveExecutionGuard:
    """Four-gate guard around a single live order. See the module docstring.

    Composes the existing `RiskValidator` (which owns the structural
    per-action + daily-loss limits) rather than re-implementing them; the
    guard adds the arming gate, the human-verdict gate, and the live
    exchange-state breakers (balance floor) that the validator can't see.
    """

    def __init__(
        self,
        *,
        client: OrderClient,
        risk_validator: RiskValidator,
        verdict_path: Path = DEFAULT_VERDICT_PATH,
        min_required_balance_cents: int = DEFAULT_MIN_REQUIRED_BALANCE_CENTS,
        min_settled_trades: int = DEFAULT_MIN_SETTLED_TRADES,
        min_cap_weighted_return: float = DEFAULT_MIN_CAP_WEIGHTED_RETURN,
    ) -> None:
        self.client = client
        self.risk_validator = risk_validator
        self.verdict_path = verdict_path
        self.min_required_balance_cents = min_required_balance_cents
        self.min_settled_trades = min_settled_trades
        self.min_cap_weighted_return = min_cap_weighted_return

    # ---- Gate 1: human paper-validation verdict (the hard disarm) ----

    def paper_validation_passed(self) -> bool:
        """True only if a verdict artifact exists and clears every bar."""
        v = load_verdict(self.verdict_path)
        if v is None:
            log.critical("live_blocked_no_verdict", path=str(self.verdict_path))
            return False
        if not v.passed:
            log.critical("live_blocked_verdict_not_passed", path=str(self.verdict_path))
            return False
        if v.settled_trades < self.min_settled_trades:
            log.critical(
                "live_blocked_too_few_settled",
                settled=v.settled_trades,
                need=self.min_settled_trades,
            )
            return False
        if v.cap_weighted_return < self.min_cap_weighted_return:
            log.critical(
                "live_blocked_return_below_bar",
                cap_weighted=v.cap_weighted_return,
                need=self.min_cap_weighted_return,
            )
            return False
        return True

    # ---- Gate 2: live exchange-state circuit breakers ----

    async def verify_safety_breakers(self) -> bool:
        """Balance above the floor and daily loss below the cap.

        Fails CLOSED: any error fetching live state returns False.
        """
        try:
            balance = await self.client.get_balance()
        except Exception as exc:  # fail closed — unknown state is unsafe
            log.error("breaker_balance_fetch_failed", error=str(exc))
            return False
        if balance.balance_cents < self.min_required_balance_cents:
            log.critical(
                "breaker_balance_below_floor",
                balance_cents=balance.balance_cents,
                floor_cents=self.min_required_balance_cents,
            )
            return False
        cap_cents = int(self.risk_validator.max_daily_loss_usd * 100)
        if self.risk_validator.daily_realized_loss_cents >= cap_cents:
            log.critical(
                "breaker_daily_loss_cap",
                loss_cents=self.risk_validator.daily_realized_loss_cents,
                cap_cents=cap_cents,
            )
            return False
        return True

    # ---- The absolute final gate ----

    async def execute_live_decision(
        self,
        intent: LiveOrderIntent,
        *,
        is_live_armed: bool,
    ) -> PlacedOrder | None:
        """Place `intent` live iff all four gates pass; else return None.

        Returns the `PlacedOrder` on success, `None` on any block (with the
        reason logged). Never raises for a blocked order — only a genuine
        place_order API failure propagates.
        """
        # Gate 0: explicit arming.
        if not is_live_armed:
            log.info(
                "live_dry_run",
                ticker=intent.ticker,
                side=intent.side,
                price=intent.price_cents,
                count=intent.count,
            )
            return None
        # Gate 1: human paper-validation verdict.
        if not self.paper_validation_passed():
            return None
        # Gate 2: live exchange-state breakers.
        if not await self.verify_safety_breakers():
            return None
        # Gate 3: structural risk validation on the concrete order.
        action = EnterLimit(
            market_ticker=intent.ticker,
            side=intent.side,
            price_cents=intent.price_cents,
            count=intent.count,
            client_order_id=intent.client_order_id,
            action=intent.action,
        )
        decision = self.risk_validator.validate(action)
        if not decision.allow:
            log.warning(
                "live_blocked_risk",
                ticker=intent.ticker,
                violations=[v.code for v in decision.violations],
            )
            return None
        # All gates passed — send it.
        log.warning(
            "placing_live_order",
            ticker=intent.ticker,
            side=intent.side,
            action=intent.action,
            price_cents=intent.price_cents,
            count=intent.count,
            cid=intent.client_order_id,
        )
        return await self.client.place_order(
            ticker=intent.ticker,
            side=intent.side,
            action=intent.action,
            count=intent.count,
            price_cents=intent.price_cents,
            client_order_id=intent.client_order_id,
        )
