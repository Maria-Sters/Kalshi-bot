"""Tests for scripts/run_swarm.py pure helpers.

The live network loop (`run`) is operator-validated against Polymarket +
DuckDuckGo + a local Ollama. These cover the deterministic, network-free
helpers: arg parsing, config mapping, engine wiring, and report formatting.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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

_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("run_swarm", _HERE / "scripts" / "run_swarm.py")
assert _SPEC is not None and _SPEC.loader is not None
rs = importlib.util.module_from_spec(_SPEC)
sys.modules["run_swarm"] = rs
_SPEC.loader.exec_module(rs)


def test_parse_args_defaults() -> None:
    a = rs._parse_args([])
    assert a.model == "llama3"
    assert a.max_markets == 3
    assert a.scan_limit == 200
    assert a.min_yes_price == 0.15
    assert a.max_yes_price == 0.85
    assert a.rounds == 2
    assert a.bankroll_usd == 1000.0
    assert a.kelly_multiplier == 0.5
    assert a.min_edge == 0.05


def test_parse_args_overrides() -> None:
    a = rs._parse_args([
        "--model", "mistral", "--max-markets", "10",
        "--min-yes-price", "0.2", "--rounds", "3", "--bankroll-usd", "500",
    ])
    assert a.model == "mistral"
    assert a.max_markets == 10
    assert a.min_yes_price == 0.2
    assert a.rounds == 3
    assert a.bankroll_usd == 500.0


def test_build_engine_wires_config_and_free_providers() -> None:
    a = rs._parse_args([
        "--max-markets", "7", "--scan-limit", "120",
        "--min-yes-price", "0.2", "--max-yes-price", "0.8",
        "--rounds", "3", "--bankroll-usd", "250", "--model", "phi3",
    ])
    engine, _client, llm = rs._build_engine(a)
    assert engine.config.max_markets == 7
    assert engine.config.scan_limit == 120
    assert engine.config.min_yes_price == 0.2
    assert engine.config.max_yes_price == 0.8
    assert engine.swarm.rounds == 3
    assert engine.risk_manager.bankroll_usd == 250.0
    assert llm.model == "phi3"
    # Free providers wired into the protocol seams.
    assert isinstance(engine.gatherer.provider, DuckDuckGoSearchProvider)
    assert isinstance(engine.swarm.llm, OllamaLLMClient)
    assert isinstance(engine.risk_manager.llm, OllamaLLMClient)


def test_format_decision_contains_key_fields() -> None:
    market = BinaryMarket(
        market_id="42", question="Will the U.S. invade Iran before 2027?",
        slug="x", yes_price=0.26, no_price=0.74, end_date_iso="2027-01-01",
    )
    bull = AnalystArgument(stance=AnalystStance.BULL, thesis="up", estimated_probability=0.55)
    bear = AnalystArgument(stance=AnalystStance.BEAR, thesis="down", estimated_probability=0.20)
    decision = SwarmDecision(
        market=market,
        assessment=RiskAssessment(
            market_id="42", final_probability=0.40, market_implied_probability=0.26,
            edge=0.14, action=TradeAction.BUY_YES, kelly_fraction=0.095,
            suggested_stake_usd=94.59, rationale="bull case holds",
        ),
        transcript=DebateTranscript(
            market_id="42", bull=bull, bear=bear,
            exchanges=(DebateRound(number=1, bull=bull, bear=bear),),
        ),
    )
    out = rs._format_decision(decision)
    assert "BUY_YES" in out
    assert "94.59" in out
    assert "0.260" in out and "0.400" in out  # prior + swarm probability
    assert "bull case holds" in out
