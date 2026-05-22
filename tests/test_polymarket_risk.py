"""Tests for polymarket_swarm.risk.

Covers the deterministic Kelly sizing (recommend_position / build_assessment),
the adjudication parser, and the full assess() path driven by a fake LLM
(no key/network). Malformed adjudications must fall back to the prior -> PASS.
"""
from __future__ import annotations

import asyncio

import pytest

from polymarket_swarm.models import (
    AnalystArgument,
    AnalystStance,
    BinaryMarket,
    DebateRound,
    DebateTranscript,
    MarketContext,
    MarketIntelligence,
    SwarmConfig,
    TradeAction,
)
from polymarket_swarm.risk import (
    RiskManager,
    parse_adjudication,
    recommend_position,
)


def _ctx(yes: float = 0.30) -> MarketContext:
    market = BinaryMarket(
        market_id="42", question="Will X?", slug="x",
        yes_price=yes, no_price=1.0 - yes, end_date_iso="2027-01-01",
    )
    return MarketContext(market=market, intelligence=MarketIntelligence(market_id="42", query="q"))


def _transcript() -> DebateTranscript:
    bull = AnalystArgument(
        stance=AnalystStance.BULL, thesis="up", key_points=("a",),
        estimated_probability=0.6, confidence=0.6,
    )
    bear = AnalystArgument(
        stance=AnalystStance.BEAR, thesis="down", key_points=("b",),
        estimated_probability=0.3, confidence=0.5,
    )
    return DebateTranscript(
        market_id="42", bull=bull, bear=bear,
        exchanges=(DebateRound(number=1, bull=bull, bear=bear),),
    )


class _FakeLLM:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict[str, str]] = []

    async def complete(self, *, system: str, prompt: str) -> str:
        self.calls.append({"system": system, "prompt": prompt})
        return self.reply


# -------------------- recommend_position (Kelly) --------------------


def test_recommend_position_buy_yes_half_kelly() -> None:
    action, edge, frac = recommend_position(
        0.60, 0.50, kelly_multiplier=0.5, max_fraction=0.25, min_edge=0.05,
    )
    assert action is TradeAction.BUY_YES
    assert abs(edge - 0.10) < 1e-9
    assert abs(frac - 0.10) < 1e-9  # full-Kelly 0.2 * 0.5


def test_recommend_position_buy_no() -> None:
    action, edge, frac = recommend_position(0.40, 0.50)
    assert action is TradeAction.BUY_NO
    assert edge < 0
    assert frac > 0


def test_recommend_position_pass_below_min_edge() -> None:
    action, _edge, frac = recommend_position(0.52, 0.50, min_edge=0.05)
    assert action is TradeAction.PASS
    assert frac == 0.0


def test_recommend_position_caps_fraction() -> None:
    action, _edge, frac = recommend_position(
        0.95, 0.50, kelly_multiplier=1.0, max_fraction=0.25, min_edge=0.05,
    )
    assert action is TradeAction.BUY_YES
    assert frac == 0.25  # full-Kelly 0.9 capped


# -------------------- build_assessment (sizing) --------------------


def test_build_assessment_sizes_from_probability() -> None:
    rm = RiskManager(bankroll_usd=1000.0, kelly_multiplier=0.5, max_kelly_fraction=0.25)
    ra = rm.build_assessment(_ctx(yes=0.50), 0.60, rationale="r")
    assert ra.action is TradeAction.BUY_YES
    assert abs(ra.edge - 0.10) < 1e-9
    assert abs(ra.kelly_fraction - 0.10) < 1e-9
    assert ra.suggested_stake_usd == 100.0  # 0.10 * 1000
    assert ra.market_implied_probability == 0.50
    assert ra.rationale == "r"


def test_from_config_passes_sizing_knobs() -> None:
    cfg = SwarmConfig(
        bankroll_usd=500.0, kelly_multiplier=0.25,
        max_kelly_fraction=0.1, min_edge=0.08,
    )
    rm = RiskManager.from_config(cfg)
    assert rm.bankroll_usd == 500.0
    assert rm.kelly_multiplier == 0.25
    assert rm.max_kelly_fraction == 0.1
    assert rm.min_edge == 0.08


# -------------------- parse_adjudication --------------------


def test_parse_adjudication_wellformed() -> None:
    p, r = parse_adjudication(
        "PROBABILITY: 0.42\nRATIONALE: bull case is stronger\n", default_probability=0.3,
    )
    assert abs(p - 0.42) < 1e-9
    assert r == "bull case is stronger"


def test_parse_adjudication_missing_prob_falls_back_to_default() -> None:
    p, r = parse_adjudication("RATIONALE: unclear\n", default_probability=0.3)
    assert p == 0.3
    assert r == "unclear"


def test_parse_adjudication_clamps() -> None:
    p, _ = parse_adjudication("PROBABILITY: 1.4\n", default_probability=0.3)
    assert p == 1.0


# -------------------- assess() end-to-end (fake LLM) --------------------


def test_assess_end_to_end_with_fake_llm() -> None:
    llm = _FakeLLM("PROBABILITY: 0.62\nRATIONALE: bull case holds\n")
    rm = RiskManager(llm, bankroll_usd=1000.0)
    ra = asyncio.run(rm.assess(_ctx(yes=0.50), _transcript()))
    assert abs(ra.final_probability - 0.62) < 1e-9
    assert ra.action is TradeAction.BUY_YES
    assert ra.rationale == "bull case holds"
    assert ra.suggested_stake_usd > 0
    # The adjudicator was shown both personas + the prior.
    prompt = llm.calls[0]["prompt"]
    assert "BULL" in prompt and "BEAR" in prompt and "PRIOR" in prompt


def test_assess_malformed_reply_falls_back_to_prior_and_passes() -> None:
    llm = _FakeLLM("the bull seems right, no numbers here")
    rm = RiskManager(llm, bankroll_usd=1000.0)
    ra = asyncio.run(rm.assess(_ctx(yes=0.30), _transcript()))
    assert ra.final_probability == 0.30  # fell back to the market prior
    assert ra.action is TradeAction.PASS
    assert ra.suggested_stake_usd == 0.0


def test_adjudicate_without_llm_raises() -> None:
    with pytest.raises(RuntimeError, match="LLMClient"):
        asyncio.run(RiskManager(None)._adjudicate(_ctx(), _transcript()))
