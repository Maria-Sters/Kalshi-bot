"""Risk management: adjudicate the debate, then size the bet.

The `RiskManager` does two things:

  1. Adjudicate the Bull/Bear transcript into one calibrated Bayesian
     P(YES) via a neutral-adjudicator LLM prompt. The logic lives here
     against the `LLMClient` protocol; the concrete Anthropic adapter is
     deferred and fake-driven in tests.
  2. Turn that probability + the live market price into a concrete
     position: edge, Kelly fraction, and a USD stake (pure, deterministic).

A malformed adjudication falls back to the market prior, which sizes to a
PASS - so a bad LLM reply never invents an edge.
"""
from __future__ import annotations

import re
from typing import Protocol

from polymarket_swarm.models import (
    AnalystArgument,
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


_NUMBER_RE = re.compile(r"[-+]?\d*\.?\d+")

ADJUDICATOR_RESPONSE_FORMAT = (
    "Respond in EXACTLY this format and nothing else:\n"
    "PROBABILITY: <calibrated P(YES) as a decimal in 0..1>\n"
    "RATIONALE: <one or two sentences>\n"
)


def parse_adjudication(text: str, *, default_probability: float) -> tuple[float, str]:
    """Parse the adjudicator reply into `(probability, rationale)`.

    Deterministic + tolerant: PROBABILITY is clamped to [0, 1]; if it is
    missing or unparseable the probability falls back to
    `default_probability` (pass the market prior, so a malformed reply
    yields zero edge -> PASS). RATIONALE is the text after the label.
    """
    probability = default_probability
    rationale = ""
    for line in text.splitlines():
        prob_match = re.match(r"^\s*PROBABILITY\s*:(.*)$", line, re.IGNORECASE)
        if prob_match:
            num = _NUMBER_RE.search(prob_match.group(1))
            if num is not None:
                try:
                    probability = float(num.group())
                except ValueError:
                    pass
            continue
        rat_match = re.match(r"^\s*RATIONALE\s*:(.*)$", line, re.IGNORECASE)
        if rat_match:
            rationale = rat_match.group(1).strip()
    return _clamp01(probability), rationale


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

        Adjudicates the transcript into a calibrated P(YES) (LLM) and then
        sizes the position deterministically via `build_assessment`.
        """
        probability, rationale = await self._adjudicate(context, transcript)
        return self.build_assessment(context, probability, rationale=rationale)

    async def _adjudicate(
        self, context: MarketContext, transcript: DebateTranscript
    ) -> tuple[float, str]:
        """Collapse the Bull/Bear debate into one calibrated P(YES) + rationale.

        Prompts the LLM as a neutral adjudicator: weigh each side by evidence
        quality and logic (NOT stated confidence) against the market prior,
        updating only as far as the evidence justifies. Parsing falls back to
        the market prior on a malformed reply. Raises if no LLM is set.
        """
        if self.llm is None:
            raise RuntimeError("RiskManager requires an LLMClient to adjudicate")
        reply = await self.llm.complete(
            system=self._adjudicator_system_prompt(),
            prompt=self._adjudicator_prompt(context, transcript),
        )
        return parse_adjudication(reply, default_probability=context.market.yes_price)

    def _adjudicator_system_prompt(self) -> str:
        """Neutral-adjudicator mandate + the required output format."""
        return (
            "You are a neutral risk adjudicator for a binary prediction market. "
            "A Bull and a Bear analyst have debated it. Weigh their arguments by "
            "EVIDENCE QUALITY and logical soundness - not by their stated "
            "confidence - against the market-implied prior, and update from that "
            "prior only as far as the evidence justifies (stay well-calibrated; "
            "avoid overconfidence). Output a single calibrated P(YES).\n\n"
            + ADJUDICATOR_RESPONSE_FORMAT
        )

    def _adjudicator_prompt(
        self, context: MarketContext, transcript: DebateTranscript
    ) -> str:
        """Present the market prior + both final arguments to adjudicate."""
        market = context.market
        rounds = len(transcript.exchanges) or 1
        lines = [
            f"MARKET: {market.question}",
            f"MARKET PRIOR (implied P(YES)): {market.yes_price:.3f}",
            "",
            f"DEBATE - final positions after {rounds} round(s):",
            self._format_argument("BULL", transcript.bull),
            self._format_argument("BEAR", transcript.bear),
            "",
            "Give your calibrated probability in the required format.",
        ]
        return "\n".join(lines)

    @staticmethod
    def _format_argument(label: str, argument: AnalystArgument) -> str:
        points = "; ".join(argument.key_points) or "(none)"
        return (
            f"{label}: P(YES)={argument.estimated_probability:.3f} "
            f"(self-confidence {argument.confidence:.2f})\n"
            f"  thesis: {argument.thesis}\n"
            f"  points: {points}"
        )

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
