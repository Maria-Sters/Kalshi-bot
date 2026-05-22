"""Orchestration: tie the four components into one decision pipeline.

`PolymarketSwarmEngine` owns the data flow and nothing else — it injects
the client, gatherer, swarm, and risk manager and threads a market through
them:

    fetch_active_markets ->  (per market)
        gather -> MarketContext -> debate -> assess -> SwarmDecision

`run_once` is resilient: a per-market failure (a flaky local-LLM call, a
transient API error) is logged and skipped, not propagated — one bad market
must not abort an unattended batch (e.g. a Hermes-triggered topic sweep).
"""
from __future__ import annotations

import logging

from polymarket_swarm.client import PolymarketClient
from polymarket_swarm.intelligence import IntelligenceGatherer
from polymarket_swarm.models import (
    BinaryMarket,
    MarketContext,
    SwarmConfig,
    SwarmDecision,
    TradeAction,
    now_ms,
)
from polymarket_swarm.risk import RiskManager
from polymarket_swarm.swarm import AnalystSwarm

log = logging.getLogger(__name__)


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
        liquidity/band/topic filters client-side, then evaluates the top
        `config.max_markets` survivors. A per-market failure is logged +
        SKIPPED (the batch is resilient — important for unattended runs).
        Sequential by design — bounded concurrency is a later refinement.
        """
        candidates = await self.client.fetch_active_markets(
            limit=self.config.scan_limit,
            min_liquidity_usd=self.config.min_liquidity_usd,
            min_yes_price=self.config.min_yes_price,
            max_yes_price=self.config.max_yes_price,
            topic=self.config.topic,
        )
        decisions: list[SwarmDecision] = []
        for market in candidates[: self.config.max_markets]:
            try:
                decisions.append(await self.evaluate_market(market))
            except Exception as exc:  # one flaky market != a failed batch
                log.warning(
                    "evaluate_market failed for %s: %s", market.market_id, exc,
                )
        return decisions


def edge_distribution(decisions: list[SwarmDecision]) -> dict[str, float]:
    """Signed-edge (swarm - prior) summary over a batch of decisions.

    A persistently positive `mean_edge` with `above` >> `below` is the
    signature of a directional (e.g. Bull) lean; balanced counts mean the
    swarm isn't systematically biased. Shared by the CLI report and the MCP
    topic-sweep summary so they agree on the numbers.
    """
    edges = [d.assessment.edge for d in decisions]
    n = len(edges)
    actionable = sum(
        1 for d in decisions if d.assessment.action is not TradeAction.PASS
    )
    return {
        "n": n,
        "mean_edge": (sum(edges) / n) if n else 0.0,
        "mean_abs_edge": (sum(abs(e) for e in edges) / n) if n else 0.0,
        "above": sum(1 for e in edges if e > 0),
        "below": sum(1 for e in edges if e < 0),
        "equal": sum(1 for e in edges if e == 0),
        "actionable": actionable,
    }
