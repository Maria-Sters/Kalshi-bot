"""Orchestration: tie the four components into one decision pipeline.

`PolymarketSwarmEngine` owns the data flow and nothing else — it injects
the client, gatherer, swarm, and risk manager and threads a market through
them:

    fetch_active_markets ->  (per market)
        gather -> MarketContext -> debate -> assess -> SwarmDecision

The orchestration itself IS implemented (it's the pipeline under review);
it simply awaits components whose leaf calls are still scaffold stubs, so
`run_once` will surface a `NotImplementedError` from the first un-wired
dependency rather than from the engine. That's intentional: the wiring is
real and reviewable now, the integrations land later.
"""
from __future__ import annotations

from polymarket_swarm.client import PolymarketClient
from polymarket_swarm.intelligence import IntelligenceGatherer
from polymarket_swarm.models import (
    BinaryMarket,
    MarketContext,
    SwarmConfig,
    SwarmDecision,
    now_ms,
)
from polymarket_swarm.risk import RiskManager
from polymarket_swarm.swarm import AnalystSwarm


class PolymarketSwarmEngine:
    """Coordinates client -> gatherer -> swarm -> risk manager.

    Parameters
    ----------
    client:
        Source of active binary markets.
    gatherer:
        Builds `MarketIntelligence` per market.
    swarm:
        Runs the Bull/Bear debate.
    risk_manager:
        Adjudicates the debate and sizes the bet.
    config:
        Discovery + sizing knobs for the pass.
    """

    def __init__(
        self,
        *,
        client: PolymarketClient,
        gatherer: IntelligenceGatherer,
        swarm: AnalystSwarm,
        risk_manager: RiskManager,
        config: SwarmConfig | None = None,
    ) -> None:
        self.client = client
        self.gatherer = gatherer
        self.swarm = swarm
        self.risk_manager = risk_manager
        self.config = config or SwarmConfig()

    async def evaluate_market(self, market: BinaryMarket) -> SwarmDecision:
        """Run one market through the full pipeline.

        gather intelligence -> assemble context -> debate -> assess ->
        package as a `SwarmDecision`. This is the canonical per-market data
        flow; each `await` is a seam a concrete component fills in.
        """
        intelligence = await self.gatherer.gather(market)
        context = MarketContext(
            market=market,
            intelligence=intelligence,
            assembled_at_ms=now_ms(),
        )
        transcript = await self.swarm.debate(context)
        assessment = await self.risk_manager.assess(context, transcript)
        return SwarmDecision(
            market=market,
            assessment=assessment,
            transcript=transcript,
            decided_at_ms=now_ms(),
        )

    async def run_once(self) -> list[SwarmDecision]:
        """Evaluate one batch of active markets and return the decisions.

        Scans `config.scan_limit` active markets, applies the
        liquidity/band filters client-side, then evaluates the top
        `config.max_markets` survivors. Sequential by design — bounded
        concurrency is a later refinement once rate limits matter.
        """
        candidates = await self.client.fetch_active_markets(
            limit=self.config.scan_limit,
            min_liquidity_usd=self.config.min_liquidity_usd,
            min_yes_price=self.config.min_yes_price,
            max_yes_price=self.config.max_yes_price,
        )
        decisions: list[SwarmDecision] = []
        for market in candidates[: self.config.max_markets]:
            decisions.append(await self.evaluate_market(market))
        return decisions
