"""Tests for polymarket_swarm.engine — the orchestration wiring.

Uses fakes for the four components (duck-typed) to verify the data flow
end-to-end without any network/LLM: that `evaluate_market` threads
gather -> context -> debate -> assess -> SwarmDecision, and that
`run_once` passes the config's discovery knobs (incl. the uncertainty
band) to the client.
"""
from __future__ import annotations

import asyncio
from typing import Any

from polymarket_swarm.engine import PolymarketSwarmEngine
from polymarket_swarm.models import (
    AnalystArgument,
    AnalystStance,
    BinaryMarket,
    DebateTranscript,
    MarketContext,
    MarketIntelligence,
    RiskAssessment,
    SwarmConfig,
    SwarmDecision,
    TradeAction,
)


def _market(market_id: str = "1", yes: float = 0.4) -> BinaryMarket:
    return BinaryMarket(
        market_id=market_id, question="Will X happen?", slug="x",
        yes_price=yes, no_price=1.0 - yes,
        end_date_iso="2026-06-01T00:00:00Z", liquidity_usd=1e5,
    )


class _FakeClient:
    def __init__(self, markets: list[BinaryMarket]) -> None:
        self.markets = markets
        self.calls: list[dict[str, Any]] = []

    async def fetch_active_markets(self, **kwargs: Any) -> list[BinaryMarket]:
        self.calls.append(kwargs)
        return self.markets


class _FakeGatherer:
    async def gather(self, market: BinaryMarket) -> MarketIntelligence:
        return MarketIntelligence(market_id=market.market_id, query="q")


class _FakeSwarm:
    async def debate(self, context: MarketContext) -> DebateTranscript:
        return DebateTranscript(
            market_id=context.market.market_id,
            bull=AnalystArgument(
                stance=AnalystStance.BULL, thesis="up", estimated_probability=0.6,
            ),
            bear=AnalystArgument(
                stance=AnalystStance.BEAR, thesis="down", estimated_probability=0.3,
            ),
        )


class _FakeRisk:
    async def assess(
        self, context: MarketContext, transcript: DebateTranscript
    ) -> RiskAssessment:
        return RiskAssessment(
            market_id=context.market.market_id,
            final_probability=0.5,
            market_implied_probability=context.market.yes_price,
            edge=0.1,
            action=TradeAction.BUY_YES,
            kelly_fraction=0.1,
            suggested_stake_usd=10.0,
        )


def _engine(
    markets: list[BinaryMarket], config: SwarmConfig | None = None
) -> PolymarketSwarmEngine:
    return PolymarketSwarmEngine(
        client=_FakeClient(markets),  # type: ignore[arg-type]
        gatherer=_FakeGatherer(),  # type: ignore[arg-type]
        swarm=_FakeSwarm(),  # type: ignore[arg-type]
        risk_manager=_FakeRisk(),  # type: ignore[arg-type]
        config=config,
    )


def test_evaluate_market_threads_the_pipeline() -> None:
    decision = asyncio.run(_engine([]).evaluate_market(_market()))
    assert isinstance(decision, SwarmDecision)
    assert decision.market.market_id == "1"
    assert decision.assessment.action == TradeAction.BUY_YES
    assert decision.transcript.bull.stance == AnalystStance.BULL
    assert decision.transcript.bear.stance == AnalystStance.BEAR


def test_run_once_passes_discovery_knobs_to_client() -> None:
    engine = _engine(
        [_market("42")],
        config=SwarmConfig(
            min_yes_price=0.2, max_yes_price=0.8,
            max_markets=7, scan_limit=50, min_liquidity_usd=3000.0,
            topic="iran",
        ),
    )
    decisions = asyncio.run(engine.run_once())
    assert [d.market.market_id for d in decisions] == ["42"]
    call = engine.client.calls[0]  # type: ignore[attr-defined]
    assert call["limit"] == 50  # scan_limit (page size), NOT max_markets
    assert call["min_liquidity_usd"] == 3000.0
    assert call["min_yes_price"] == 0.2
    assert call["max_yes_price"] == 0.8
    assert call["topic"] == "iran"


def test_run_once_slices_candidates_to_max_markets() -> None:
    markets = [_market(str(i)) for i in range(5)]
    engine = _engine(markets, config=SwarmConfig(max_markets=2, scan_limit=100))
    decisions = asyncio.run(engine.run_once())
    assert [d.market.market_id for d in decisions] == ["0", "1"]


def test_run_once_empty_when_no_markets() -> None:
    assert asyncio.run(_engine([]).run_once()) == []


def test_run_once_skips_failed_markets() -> None:
    class _FlakySwarm(_FakeSwarm):
        async def debate(self, context: MarketContext) -> DebateTranscript:
            if context.market.market_id == "1":
                raise RuntimeError("transient ollama hiccup")
            return await super().debate(context)

    markets = [_market(str(i)) for i in range(3)]
    engine = PolymarketSwarmEngine(
        client=_FakeClient(markets),  # type: ignore[arg-type]
        gatherer=_FakeGatherer(),  # type: ignore[arg-type]
        swarm=_FlakySwarm(),  # type: ignore[arg-type]
        risk_manager=_FakeRisk(),  # type: ignore[arg-type]
        config=SwarmConfig(max_markets=5),
    )
    decisions = asyncio.run(engine.run_once())
    assert [d.market.market_id for d in decisions] == ["0", "2"]  # "1" skipped
