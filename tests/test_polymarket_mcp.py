"""Tests for polymarket_swarm.mcp_server.

The blocking stdio loop (`mcp.run`) is operator-validated. These cover the
testable core: response formatting, free-provider wiring, and the
`_analyze_market` happy + error paths (with a monkeypatched engine builder
so no Ollama/network is needed).
"""
from __future__ import annotations

import asyncio

import polymarket_swarm.mcp_server as mcp_server
from polymarket_swarm.models import (
    AnalystArgument,
    AnalystStance,
    BinaryMarket,
    DebateRound,
    DebateTranscript,
    RiskAssessment,
    SwarmDecision,
    TradeAction,
)
from polymarket_swarm.providers import DuckDuckGoSearchProvider, OllamaLLMClient


def _decision(
    *,
    market_id: str = "M1",
    final_p: float = 0.42,
    edge: float = 0.12,
    action: TradeAction = TradeAction.BUY_YES,
    stake: float = 84.59,
    rationale: str = "bull case holds",
) -> SwarmDecision:
    market = BinaryMarket(
        market_id=market_id, question="Will X?", slug="",
        yes_price=0.30, no_price=0.70, end_date_iso="",
    )
    bull = AnalystArgument(stance=AnalystStance.BULL, thesis="up", estimated_probability=0.5)
    bear = AnalystArgument(stance=AnalystStance.BEAR, thesis="down", estimated_probability=0.3)
    return SwarmDecision(
        market=market,
        assessment=RiskAssessment(
            market_id=market_id, final_probability=final_p,
            market_implied_probability=0.30, edge=edge, action=action,
            kelly_fraction=0.08, suggested_stake_usd=stake, rationale=rationale,
        ),
        transcript=DebateTranscript(
            market_id=market_id, bull=bull, bear=bear,
            exchanges=(DebateRound(number=1, bull=bull, bear=bear),),
        ),
    )


class _FakeEngine:
    def __init__(self, result) -> None:
        self._result = result

    async def evaluate_market(self, market):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _Closable:
    async def aclose(self) -> None:
        return None


def test_format_decision_has_required_fields() -> None:
    out = mcp_server._format_decision("M1", _decision())
    assert "SWARM ANALYSIS COMPLETE" in out
    assert "0.42" in out       # swarm probability
    assert "+0.12" in out      # edge
    assert "BUY_YES" in out
    assert "84.59" in out      # allocation
    assert "bull case holds" in out


def test_build_engine_wires_free_providers() -> None:
    engine, _client, _llm = mcp_server._build_engine()
    assert isinstance(engine.gatherer.provider, DuckDuckGoSearchProvider)
    assert isinstance(engine.swarm.llm, OllamaLLMClient)
    assert isinstance(engine.risk_manager.llm, OllamaLLMClient)
    assert engine.risk_manager.bankroll_usd == mcp_server._BANKROLL_USD


def test_analyze_market_happy_path(monkeypatch) -> None:
    monkeypatch.setattr(
        mcp_server, "_build_engine",
        lambda: (_FakeEngine(_decision()), _Closable(), _Closable()),
    )
    out = asyncio.run(mcp_server._analyze_market("M1", "Will X?", 0.30))
    assert "SWARM ANALYSIS COMPLETE" in out
    assert "0.42" in out
    assert "bull case holds" in out


def test_analyze_market_error_returns_friendly_message(monkeypatch) -> None:
    monkeypatch.setattr(
        mcp_server, "_build_engine",
        lambda: (_FakeEngine(RuntimeError("All connection attempts failed")),
                 _Closable(), _Closable()),
    )
    out = asyncio.run(mcp_server._analyze_market("M1", "Will X?", 0.30))
    assert "Error executing swarm analysis" in out
    assert "ollama run" in out  # friendly Ollama hint


# -------------------- run_topic_sweep --------------------


class _FakeSweepEngine:
    def __init__(self, result) -> None:
        self._result = result

    async def run_once(self):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def test_format_sweep_with_decisions() -> None:
    decisions = [
        _decision(market_id="A", final_p=0.40, edge=0.10, action=TradeAction.BUY_YES),
        _decision(market_id="B", final_p=0.20, edge=-0.10, action=TradeAction.BUY_NO),
    ]
    out = mcp_server._format_sweep("iran", decisions)
    assert "TOPIC SWEEP: iran" in out
    assert "2 contested market" in out
    assert "EDGE DISTRIBUTION" in out
    assert "n=2" in out
    assert "swarm>prior=1" in out and "swarm<prior=1" in out


def test_format_sweep_empty() -> None:
    out = mcp_server._format_sweep("nonexistent", [])
    assert "TOPIC SWEEP: nonexistent" in out
    assert "No contested markets" in out


def test_topic_sweep_happy_path(monkeypatch) -> None:
    decisions = [_decision(market_id="A", edge=0.10)]
    monkeypatch.setattr(
        mcp_server, "_build_engine",
        lambda topic=None: (_FakeSweepEngine(decisions), _Closable(), _Closable()),
    )
    out = asyncio.run(mcp_server._topic_sweep("iran"))
    assert "TOPIC SWEEP: iran" in out
    assert "EDGE DISTRIBUTION" in out


def test_topic_sweep_error_returns_friendly_message(monkeypatch) -> None:
    monkeypatch.setattr(
        mcp_server, "_build_engine",
        lambda topic=None: (
            _FakeSweepEngine(RuntimeError("All connection attempts failed")),
            _Closable(), _Closable(),
        ),
    )
    out = asyncio.run(mcp_server._topic_sweep("iran"))
    assert "Error running topic sweep" in out
    assert "ollama run" in out
