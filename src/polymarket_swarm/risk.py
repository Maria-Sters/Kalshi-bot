"""Risk management: adjudicate the debate, then size the bet.

The `RiskManager` does two things:

  1. Synthesize a single calibrated Bayesian P(YES) from the Bull/Bear
     transcript (an LLM call — SCAFFOLD: not wired yet).
  2. Turn that probability + the live market price into a concrete
     position: edge, Kelly fraction, and a USD stake (pure math — these
     ARE implemented, since they're deterministic and central to the
     data flow under review).

Splitting it this way keeps the only un-implemented part the LLM
synthesis; the sizing is real, testable, and reviewable now.
"""
from __future__ import annotations

from typing import Protocol

from polymarket_swarm.models import (
    DebateTranscript,
    MarketContext,
    RiskAssessment,
    SwarmConfig,
    TradeAction,
)


class LLMClient(Protocol):
    """Chat-completion backend used to synthesize the final probability."""

    async def complete(self, *, system: str, prompt: str) -> str:
        """Return the model completion for a system + user prompt."""
        ...


def _clamp01(x: float) -> float:
    """Clamp a probability/price into [0, 1]."""
    return max(0.0, min(1.0, x))


def _kelly_long(probability: float, cost: float) -> float:
    """Full-Kelly bankroll fraction for a contract bought at `cost`.

    The contract pays $1 with probability `probability` and $0 otherwise,
    bought at `cost` in (0, 1). Kelly-optimal fraction:

        f* = (probability - cost) / (1 - cost)

    Returns 0.0 for degenerate prices (cost <= 0 or cost >= 1). May be
    negative when the bet is -EV (caller filters by side/edge).
    """
    if cost <= 0.0 or cost >= 1.0:
        return 0.0
    return (probability - cost) / (1.0 - cost)


def recommend_position(
    probability: float,
    yes_price: float,
    *,
    kelly_multiplier: float = 0.5,
    max_fraction: float = 0.25,
    min_edge: float = 0.05,
) -> tuple[TradeAction, float, float]:
    """Decide side + size from a model probability and the market price.

    Returns `(action, signed_edge, fraction_of_bankroll)` where:

      - `signed_edge` = probability - yes_price  (>0 => YES underpriced).
      - If `abs(signed_edge) < min_edge` -> `(PASS, edge, 0.0)`.
      - Otherwise buy the +EV side and size it with fractional Kelly:
        full-Kelly * `kelly_multiplier`, then capped at `max_fraction`,
        floored at 0.

    Pure function — the deterministic core of the risk layer.
    """
    p = _clamp01(probability)
    q = _clamp01(yes_price)
    edge = p - q
    if abs(edge) < min_edge:
        return TradeAction.PASS, edge, 0.0
    if edge > 0.0:
        action = TradeAction.BUY_YES
        raw = _kelly_long(p, q)  # buy YES at q
    else:
        action = TradeAction.BUY_NO
        raw = _kelly_long(1.0 - p, 1.0 - q)  # buy NO at (1 - q)
    fraction = min(max(0.0, raw) * kelly_multiplier, max_fraction)
    return action, edge, fraction


class RiskManager:
    """Adjudicates the swarm debate and sizes the resulting bet.

    Parameters mirror `SwarmConfig`'s sizing knobs. Construct directly or
    via `from_config`.
    """

    def __init__(
        self,
        llm: LLMClient | None = None,
        *,
        bankroll_usd: float = 0.0,
        kelly_multiplier: float = 0.5,
        max_kelly_fraction: float = 0.25,
        min_edge: float = 0.05,
    ) -> None:
        self.llm = llm
        self.bankroll_usd = bankroll_usd
        self.kelly_multiplier = kelly_multiplier
        self.max_kelly_fraction = max_kelly_fraction
        self.min_edge = min_edge

    @classmethod
    def from_config(
        cls, config: SwarmConfig, *, llm: LLMClient | None = None
    ) -> RiskManager:
        """Build a RiskManager from a `SwarmConfig`'s sizing knobs."""
        return cls(
            llm,
            bankroll_usd=config.bankroll_usd,
            kelly_multiplier=config.kelly_multiplier,
            max_kelly_fraction=config.max_kelly_fraction,
            min_edge=config.min_edge,
        )

    async def assess(
        self, context: MarketContext, transcript: DebateTranscript
    ) -> RiskAssessment:
        """Produce the full risk verdict for one market.

        Synthesizes the final probability from the transcript (LLM) and then
        sizes the position deterministically via `build_assessment`.
        """
        final_probability = await self._synthesize_probability(context, transcript)
        rationale = ""  # the implemented synthesis will return this too
        return self.build_assessment(context, final_probability, rationale=rationale)

    async def _synthesize_probability(
        self, context: MarketContext, transcript: DebateTranscript
    ) -> float:
        """Collapse the Bull/Bear debate into one calibrated P(YES).

        The implementation will prompt the LLM as a neutral adjudicator —
        weighing each persona's argument, evidence quality, and stated
        confidence against the market prior — and return a probability in
        [0, 1]. SCAFFOLD: not wired yet.
        """
        raise NotImplementedError("Sprint 6 scaffold: probability synthesis not wired yet")

    def build_assessment(
        self,
        context: MarketContext,
        final_probability: float,
        *,
        rationale: str = "",
    ) -> RiskAssessment:
        """Deterministically size a position given a final probability.

        Pure sizing (no I/O): computes signed edge, picks the +EV side, and
        applies fractional Kelly (capped) to derive the bankroll fraction
        and USD stake. Implemented so the sizing data flow is concrete.
        """
        market = context.market
        action, edge, fraction = recommend_position(
            final_probability,
            market.yes_price,
            kelly_multiplier=self.kelly_multiplier,
            max_fraction=self.max_kelly_fraction,
            min_edge=self.min_edge,
        )
        stake = round(fraction * self.bankroll_usd, 2)
        return RiskAssessment(
            market_id=market.market_id,
            final_probability=_clamp01(final_probability),
            market_implied_probability=market.yes_price,
            edge=edge,
            action=action,
            kelly_fraction=fraction,
            suggested_stake_usd=stake,
            rationale=rationale,
        )
