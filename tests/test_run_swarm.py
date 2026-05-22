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
    assert a.max_markets == 20          # wide survey default
    assert a.scan_limit == 500          # scan deep to find contested markets
    assert a.out == "data/swarm_runs/swarm_edges.csv"
    assert a.topic is None              # no niche filter by default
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
        "--max-markets", "7", "--scan-limit", "120", "--topic", "bitcoin",
        "--min-yes-price", "0.2", "--max-yes-price", "0.8",
        "--rounds", "3", "--bankroll-usd", "250", "--model", "phi3",
    ])
    engine, _client, llm = rs._build_engine(a)
    assert engine.config.max_markets == 7
    assert engine.config.scan_limit == 120
    assert engine.config.topic == "bitcoin"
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


def _mk_decision(
    *, market_id: str = "M", prior: float = 0.30, swarm: float = 0.40,
    action: TradeAction = TradeAction.PASS, stake: float = 0.0, rationale: str = "r",
) -> SwarmDecision:
    bull = AnalystArgument(stance=AnalystStance.BULL, thesis="u", estimated_probability=swarm)
    bear = AnalystArgument(stance=AnalystStance.BEAR, thesis="d", estimated_probability=prior)
    return SwarmDecision(
        market=BinaryMarket(
            market_id=market_id, question=f"Will {market_id}?", slug="s",
            yes_price=prior, no_price=1.0 - prior, end_date_iso="",
        ),
        assessment=RiskAssessment(
            market_id=market_id, final_probability=swarm,
            market_implied_probability=prior, edge=swarm - prior, action=action,
            kelly_fraction=0.0, suggested_stake_usd=stake, rationale=rationale,
        ),
        transcript=DebateTranscript(
            market_id=market_id, bull=bull, bear=bear,
            exchanges=(DebateRound(number=1, bull=bull, bear=bear),),
        ),
    )


def test_edge_distribution_flags_directional_lean() -> None:
    decisions = [
        _mk_decision(market_id="A", prior=0.30, swarm=0.36),                 # above
        _mk_decision(market_id="B", prior=0.40, swarm=0.45),                 # above
        _mk_decision(market_id="C", prior=0.50, swarm=0.40, action=TradeAction.BUY_NO),  # below
        _mk_decision(market_id="D", prior=0.20, swarm=0.20),                 # equal
    ]
    d = rs.edge_distribution(decisions)
    assert d["n"] == 4
    assert d["above"] == 2
    assert d["below"] == 1
    assert d["equal"] == 1
    assert d["actionable"] == 1
    assert abs(d["mean_edge"] - 0.0025) < 1e-6  # (0.06 + 0.05 - 0.10 + 0)/4


def test_edge_distribution_empty() -> None:
    d = rs.edge_distribution([])
    assert d["n"] == 0
    assert d["mean_edge"] == 0.0


def test_decision_row_maps_fields() -> None:
    row = rs._decision_row(
        "2026-05-21T00:00:00Z",
        _mk_decision(market_id="X", prior=0.30, swarm=0.40,
                     action=TradeAction.BUY_YES, stake=12.5, rationale="because"),
    )
    assert row["run_utc"] == "2026-05-21T00:00:00Z"
    assert row["market_id"] == "X"
    assert row["prior"] == 0.30
    assert row["swarm_prob"] == 0.40
    assert abs(float(row["edge"]) - 0.10) < 1e-9
    assert row["action"] == "buy_yes"
    assert row["stake_usd"] == 12.5
    assert row["rationale"] == "because"


def test_write_edge_log_appends_with_single_header(tmp_path: Path) -> None:
    out = tmp_path / "nested" / "edges.csv"
    rs._write_edge_log(out, [rs._decision_row("R1", _mk_decision(market_id="A"))])
    rs._write_edge_log(out, [rs._decision_row("R2", _mk_decision(market_id="B"))])
    text = out.read_text(encoding="utf-8")
    assert text.count("run_utc") == 1  # header written exactly once
    assert "R1" in text and "R2" in text  # both runs appended
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert len(lines) == 3  # header + 2 data rows


def test_evaluate_all_skips_failures_and_keeps_survivors() -> None:
    import asyncio

    class _FlakyEngine:
        def __init__(self, fail_ids: set[str]) -> None:
            self.fail_ids = fail_ids

        async def evaluate_market(self, market: BinaryMarket) -> SwarmDecision:
            if market.market_id in self.fail_ids:
                raise RuntimeError("All connection attempts failed")
            return _mk_decision(market_id=market.market_id)

    markets = [
        BinaryMarket(
            market_id=str(i), question=f"Q{i}", slug="s",
            yes_price=0.3, no_price=0.7, end_date_iso="",
        )
        for i in range(3)
    ]
    # market "1" fails mid-survey; "0" and "2" must still come through.
    decisions, failures = asyncio.run(
        rs._evaluate_all(_FlakyEngine({"1"}), markets),  # type: ignore[arg-type]
    )
    assert failures == 1
    assert [d.market.market_id for d in decisions] == ["0", "2"]
