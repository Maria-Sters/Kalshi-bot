"""Core data structures for the Polymarket LLM-swarm pipeline.

These dataclasses define the contract that flows between the five
components (client -> gatherer -> swarm -> risk manager -> engine). They
are deliberately transport-agnostic: no HTTP, no LLM, no Polymarket SDK
types leak in here, so the pipeline shape can be reviewed in isolation.

Data flow (one market):

    BinaryMarket                      (PolymarketClient.fetch_active_markets)
        |
        v  + MarketIntelligence       (IntelligenceGatherer.gather)
    MarketContext
        |
        v  -> DebateTranscript        (AnalystSwarm.debate: Bull vs Bear)
        |
        v  -> RiskAssessment          (RiskManager.assess: Bayesian P + Kelly)
        |
        v
    SwarmDecision                     (PolymarketSwarmEngine.evaluate_market)
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum


def now_ms() -> int:
    """Current wall-clock time in epoch milliseconds (UTC)."""
    return int(time.time() * 1000)


class AnalystStance(StrEnum):
    """The two opposing personas in the debate."""

    BULL = "bull"  # argues the market UNDERprices YES (true P(YES) is higher)
    BEAR = "bear"  # argues the market OVERprices YES (true P(YES) is lower)


class TradeAction(StrEnum):
    """The directional action the risk manager recommends."""

    BUY_YES = "buy_yes"
    BUY_NO = "buy_no"
    PASS = "pass"


@dataclass(frozen=True, slots=True)
class BinaryMarket:
    """A single active binary (YES/NO) event market on Polymarket.

    Polymarket prices ARE probabilities: a YES share trades in [0, 1] and
    pays $1 if the event resolves YES, so `yes_price` is the market-implied
    P(YES). `no_price` is the mirror (~ 1 - yes_price, modulo spread).

    Token ids are carried for future order placement and are unused by the
    analysis pipeline.
    """

    market_id: str
    question: str
    slug: str
    yes_price: float
    no_price: float
    end_date_iso: str
    volume_usd: float = 0.0
    liquidity_usd: float = 0.0
    yes_token_id: str = ""
    no_token_id: str = ""

    @property
    def implied_probability(self) -> float:
        """Market-implied P(YES) (the YES share price)."""
        return self.yes_price


@dataclass(frozen=True, slots=True)
class SearchResult:
    """One source returned by a search/news provider (Perplexity/Tavily)."""

    title: str
    url: str
    snippet: str
    published_iso: str = ""
    relevance: float = 0.0  # provider-reported score, 0..1


@dataclass(frozen=True, slots=True)
class MarketIntelligence:
    """Real-time context gathered for one market from a search/news API.

    Produced by `IntelligenceGatherer.gather`. `summary` is an optional
    provider- or LLM-condensed brief; `sources` are the raw citations the
    analyst personas may quote.
    """

    market_id: str
    query: str
    summary: str = ""
    sources: tuple[SearchResult, ...] = ()
    provider: str = ""
    gathered_at_ms: int = field(default_factory=now_ms)


@dataclass(frozen=True, slots=True)
class MarketContext:
    """Everything an analyst needs to reason about one market.

    The assembled unit handed to the `AnalystSwarm` and the `RiskManager`:
    the market itself plus the gathered intelligence. Keeping these bundled
    means the swarm and risk manager share an identical, immutable view.
    """

    market: BinaryMarket
    intelligence: MarketIntelligence
    assembled_at_ms: int = field(default_factory=now_ms)

    @property
    def implied_probability(self) -> float:
        """Convenience passthrough to the market-implied P(YES)."""
        return self.market.implied_probability


@dataclass(frozen=True, slots=True)
class AnalystArgument:
    """One persona's case after reviewing the market context.

    `estimated_probability` is THIS persona's P(YES) in [0, 1];
    `confidence` is its self-reported certainty in [0, 1]. `cited_sources`
    are URLs drawn from the intelligence the argument leans on.
    """

    stance: AnalystStance
    thesis: str
    key_points: tuple[str, ...] = ()
    estimated_probability: float = 0.0
    confidence: float = 0.0
    cited_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DebateRound:
    """One round of the debate: the Bull and Bear arguments for that round.

    `number` is 1-based: round 1 is opening statements, rounds 2+ are
    rebuttals (each persona poking holes in the opponent's prior argument).
    """

    number: int
    bull: AnalystArgument
    bear: AnalystArgument


@dataclass(frozen=True, slots=True)
class DebateTranscript:
    """The full Bull-vs-Bear exchange for one market.

    `bull`/`bear` are the FINAL (latest, post-rebuttal) argument from each
    side - what the risk manager primarily weighs. `exchanges` is the
    per-round history (opening, rebuttal, ...) for audit + richer
    adjudication; `len(exchanges)` is the number of rounds run.
    """

    market_id: str
    bull: AnalystArgument
    bear: AnalystArgument
    exchanges: tuple[DebateRound, ...] = ()


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    """The risk manager's verdict for one market.

    `final_probability` is the synthesized Bayesian P(YES) (LLM-derived);
    everything else is the deterministic sizing computed from it and the
    market price.
    """

    market_id: str
    final_probability: float
    market_implied_probability: float
    edge: float  # signed: (final_probability - market_implied_probability)
    action: TradeAction
    kelly_fraction: float  # fraction of bankroll (post multiplier + cap)
    suggested_stake_usd: float
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class SwarmDecision:
    """End-to-end output for one market: the verdict plus its provenance.

    Carries the full `transcript` and `assessment` so a downstream review
    UI (or audit log) can show exactly why a stake was proposed.
    """

    market: BinaryMarket
    assessment: RiskAssessment
    transcript: DebateTranscript
    decided_at_ms: int = field(default_factory=now_ms)


@dataclass(frozen=True, slots=True)
class SwarmConfig:
    """Tunable knobs for one engine pass.

    Sizing knobs (bankroll/kelly/edge) are passed through to the
    `RiskManager`; discovery knobs (max markets / min liquidity / the
    uncertainty band) gate which markets the engine evaluates.
    """

    max_markets: int = 25
    # API page size to SCAN for candidates. The binary/liquidity/band
    # filters run client-side, so this must exceed max_markets (often by a
    # lot) when the band is tight - the most-liquid markets are usually
    # near-resolved longshots that the band drops. The engine slices the
    # filtered survivors down to max_markets.
    scan_limit: int = 200
    min_liquidity_usd: float = 5_000.0
    # Uncertainty band: only debate markets whose YES price sits in
    # [min_yes_price, max_yes_price]. Near-resolved longshots/locks (e.g.
    # 0.01 or 0.99) are effectively settled, so a Bull/Bear debate over them
    # is wasted compute. Defaults focus the swarm on genuinely contested
    # markets.
    min_yes_price: float = 0.15
    max_yes_price: float = 0.85
    # Optional niche filter: only evaluate markets whose question/slug
    # contains this (case-insensitive substring). None = all topics.
    topic: str | None = None
    bankroll_usd: float = 0.0
    kelly_multiplier: float = 0.5  # fractional Kelly (half-Kelly default)
    max_kelly_fraction: float = 0.25  # never stake more than 25% on one bet
    min_edge: float = 0.05  # require >=5pp model-vs-market edge to act

    def __post_init__(self) -> None:
        if not 0.0 <= self.min_yes_price <= self.max_yes_price <= 1.0:
            raise ValueError(
                f"invalid uncertainty band: "
                f"[{self.min_yes_price}, {self.max_yes_price}]"
            )
        if self.scan_limit < 1:
            raise ValueError(f"scan_limit must be >= 1, got {self.scan_limit}")
        if self.max_markets < 1:
            raise ValueError(f"max_markets must be >= 1, got {self.max_markets}")
