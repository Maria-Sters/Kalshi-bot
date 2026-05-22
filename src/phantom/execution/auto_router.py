"""Shadow execution router for cross-venue divergences. LOG-ONLY by design.

`LIVE_AUTOMATION_ENABLED` is False and must stay False for this strategy. Three
independent reasons, any one sufficient (see project memory, 2026-05-22 session):
  1. No edge has been validated -- 7 strategy classes failed honest backtests; the
     cross-venue gaps are capital-locked longshots, basis-risk by-date markets, or
     thin top-of-book that vanishes on execution.
  2. There is NO Polymarket execution client in this repo (only the analysis swarm),
     so the hedge leg cannot be placed -- a one-legged fire is a NAKED directional bet.
  3. The Kalshi leg, if it ever went live, must route through `LiveExecutionGuard`,
     whose human-written verdict gate the bot must never bypass.

So this router only ever COMPUTES and LOGS the intended two-leg trade and accumulates a
HYPOTHETICAL PnL ledger (`data/live/shadow_ledger.jsonl`). That ledger is the honest,
capital-free way to find out whether the "edge" is real in live conditions before
anyone discusses arming anything. The hypothetical PnL is a TOP-OF-BOOK UPPER BOUND --
it ignores depth, leg-risk, and slippage, so real results would be worse.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from phantom.logging import get_logger

log = get_logger(__name__)

# DO NOT flip True. Requires (all of): a validated post-fee edge, a real Polymarket
# execution client to place the hedge, and a human paper-validation verdict.
LIVE_AUTOMATION_ENABLED = False

DEFAULT_LEDGER = Path("data/live/shadow_ledger.jsonl")


def kalshi_fee(price: float) -> float:
    """Kalshi taker fee in dollars/contract: 0.07 * p * (1-p)."""
    return 0.07 * price * (1.0 - price)


@dataclass(frozen=True, slots=True)
class Divergence:
    """One cross-venue lead, already screened for basis risk by legal_guard."""

    event: str
    outcome: str
    kalshi_bid: float
    kalshi_ask: float
    pm_bid: float
    pm_ask: float
    days_to_resolve: float | None
    basis_risk: bool          # from legal_guard (advisory)
    basis_confidence: float
    basis_ok: bool            # legal_guard produced a usable answer


@dataclass(slots=True)
class ShadowTrade:
    ts: float
    event: str
    outcome: str
    direction: str            # buy_kalshi_hedge_pm | buy_pm_hedge_kalshi
    buy_venue: str
    buy_price: float
    hedge_venue: str
    hedge_price: float
    contracts: int
    gross_edge: float         # locked spread per pair, before fees
    net_edge: float           # after Kalshi fee (PM fee ~0)
    capital_usd: float
    hypothetical_pnl: float   # net_edge * contracts -- TOP-OF-BOOK UPPER BOUND
    note: str


class ShadowRouter:
    """Evaluates divergences and LOGS intended trades. Never sends an order."""

    def __init__(
        self,
        *,
        max_capital_usd: float = 10.0,
        min_net_edge: float = 0.01,
        min_confidence: float = 0.70,
        ledger_path: Path = DEFAULT_LEDGER,
    ) -> None:
        self.max_capital_usd = max_capital_usd
        self.min_net_edge = min_net_edge
        self.min_confidence = min_confidence
        self.ledger_path = ledger_path
        self.cum_pnl = 0.0
        self.n_trades = 0

    def evaluate(self, d: Divergence) -> ShadowTrade | None:
        """Decide + log a shadow trade for `d`, or skip with a logged reason."""
        # Advisory basis-risk gate: only "clean" identical-settlement pairs proceed.
        if not d.basis_ok:
            log.info("shadow_skip_guard_unusable", mkt=d.event, outcome=d.outcome)
            return None
        if d.basis_risk:
            log.info("shadow_skip_basis_risk", mkt=d.event, outcome=d.outcome,
                     conf=round(d.basis_confidence, 2))
            return None
        if d.basis_confidence < self.min_confidence:
            log.info("shadow_skip_low_confidence", mkt=d.event, outcome=d.outcome,
                     conf=round(d.basis_confidence, 2), need=self.min_confidence)
            return None

        # Two lockable directions; pick the better, fee it on the Kalshi leg.
        dir_a = d.pm_bid - d.kalshi_ask           # buy Kalshi YES @ask, hedge NO on PM
        dir_b = d.kalshi_bid - d.pm_ask           # buy PM YES @ask, hedge NO on Kalshi
        if dir_a >= dir_b:
            gross, k_price = dir_a, d.kalshi_ask
            direction, buy_v, buy_p, hedge_v, hedge_p = (
                "buy_kalshi_hedge_pm", "kalshi", d.kalshi_ask, "polymarket", d.pm_bid)
            outlay = d.kalshi_ask + (1.0 - d.pm_bid)
        else:
            gross, k_price = dir_b, d.kalshi_bid
            direction, buy_v, buy_p, hedge_v, hedge_p = (
                "buy_pm_hedge_kalshi", "polymarket", d.pm_ask, "kalshi", d.kalshi_bid)
            outlay = d.pm_ask + (1.0 - d.kalshi_bid)
        net = gross - kalshi_fee(k_price)
        if net < self.min_net_edge or outlay <= 0:
            return None

        contracts = max(1, math.floor(self.max_capital_usd / outlay))
        capital = contracts * outlay
        pnl = net * contracts
        self.cum_pnl += pnl
        self.n_trades += 1
        trade = ShadowTrade(
            ts=time.time(), event=d.event, outcome=d.outcome, direction=direction,
            buy_venue=buy_v, buy_price=round(buy_p, 4), hedge_venue=hedge_v,
            hedge_price=round(hedge_p, 4), contracts=contracts,
            gross_edge=round(gross, 4), net_edge=round(net, 4),
            capital_usd=round(capital, 2), hypothetical_pnl=round(pnl, 4),
            note="SHADOW upper-bound (top-of-book; ignores depth/leg-risk/slippage). "
                 "PM hedge leg has NO executor -- manual only.",
        )
        self._record(trade)
        if LIVE_AUTOMATION_ENABLED:  # pragma: no cover -- must stay False
            log.critical("auto_router_live_refused", mkt=d.event,
                         reason="no Polymarket executor; one-legged fire is naked; "
                                "human paper-validation verdict required")
        return trade

    def _record(self, trade: ShadowTrade) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(trade)) + "\n")
        log.info("shadow_trade", mkt=trade.event, outcome=trade.outcome,
                 dir=trade.direction, contracts=trade.contracts,
                 net_edge=trade.net_edge, hyp_pnl=trade.hypothetical_pnl,
                 cum_pnl=round(self.cum_pnl, 4))
