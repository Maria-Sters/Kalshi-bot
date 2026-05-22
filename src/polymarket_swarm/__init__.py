"""Polymarket multi-agent LLM-swarm trading (Sprint 6).

A qualitative alternative to the (now-archived) quantitative Kalshi work:
instead of a closed-form model vs the order book, a swarm of LLM personas
debates each market grounded in real-time intelligence, and a risk manager
adjudicates and sizes the bet.

Components (one module each):

    PolymarketClient     discover active binary YES/NO markets        (client)
    IntelligenceGatherer pull real-time context via search/news APIs  (intelligence)
    AnalystSwarm         Bull vs Bear debate the probability          (swarm)
    RiskManager          synthesize Bayesian P(YES) + Kelly sizing    (risk)
    PolymarketSwarmEngine orchestrate the above into decisions        (engine)

Data flow:

    fetch_active_markets -> (per market)
        gather -> MarketContext -> debate -> assess -> SwarmDecision

SCAFFOLD (Sprint 6): network + LLM calls raise `NotImplementedError`; the
deterministic risk sizing (Kelly) is implemented. The shapes and wiring
are final-enough to review the data flow before integrations are built.
"""
from __future__ import annotations

from polymarket_swarm.client import PolymarketClient
from polymarket_swarm.engine import PolymarketSwarmEngine
from polymarket_swarm.intelligence import IntelligenceGatherer, SearchProvider
from polymarket_swarm.models import (
    AnalystArgument,
    AnalystStance,
    BinaryMarket,
    DebateRound,
    DebateTranscript,
    MarketContext,
    MarketIntelligence,
    RiskAssessment,
    SearchResult,
    SwarmConfig,
    SwarmDecision,
    TradeAction,
    now_ms,
)
from polymarket_swarm.providers import DuckDuckGoSearchProvider, OllamaLLMClient
from polymarket_swarm.risk import RiskManager, recommend_position
from polymarket_swarm.swarm import AnalystSwarm, LLMClient

__all__ = [
    "AnalystArgument",
    "AnalystStance",
    "AnalystSwarm",
    "BinaryMarket",
    "DebateRound",
    "DebateTranscript",
    "DuckDuckGoSearchProvider",
    "IntelligenceGatherer",
    "LLMClient",
    "MarketContext",
    "MarketIntelligence",
    "OllamaLLMClient",
    "PolymarketClient",
    "PolymarketSwarmEngine",
    "RiskAssessment",
    "RiskManager",
    "SearchProvider",
    "SearchResult",
    "SwarmConfig",
    "SwarmDecision",
    "TradeAction",
    "now_ms",
    "recommend_position",
]
