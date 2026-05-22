"""Tests for polymarket_swarm.swarm.AnalystSwarm + parse_argument.

Drives the debate with a fake LLMClient (no key/network). Focus areas
match the build goals: system-prompt construction, debate-history
threading across rounds, and deterministic parsing of model replies.
"""
from __future__ import annotations

import asyncio

import pytest

from polymarket_swarm.models import (
    AnalystStance,
    BinaryMarket,
    MarketContext,
    MarketIntelligence,
    SearchResult,
)
from polymarket_swarm.swarm import AnalystSwarm, parse_argument


def _context() -> MarketContext:
    market = BinaryMarket(
        market_id="42", question="Will the U.S. invade Iran before 2027?",
        slug="x", yes_price=0.26, no_price=0.74, end_date_iso="2027-01-01T00:00:00Z",
    )
    intel = MarketIntelligence(
        market_id="42", query="us invade iran", summary="Tensions rising.",
        sources=(SearchResult(title="Reuters", url="https://r.com", snippet="snip"),),
    )
    return MarketContext(market=market, intelligence=intel)


class _FakeLLM:
    """Returns structured replies; encodes stance + round into the thesis so
    tests can assert what each persona saw."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def complete(self, *, system: str, prompt: str) -> str:
        self.calls.append({"system": system, "prompt": prompt})
        stance = "BULL" if "BULL analyst" in system else "BEAR"
        prob = "0.70" if stance == "BULL" else "0.30"
        kind = "rebuttal" if "(rebuttal)" in prompt else "opening"
        return (
            f"PROBABILITY: {prob}\n"
            "CONFIDENCE: 0.6\n"
            f"THESIS: {stance} {kind} thesis\n"
            "KEY_POINTS:\n"
            f"- {stance} point one\n"
            "- point two\n"
            "SOURCES:\n"
            f"- https://example.com/{stance.lower()}\n"
        )


# -------------------- parse_argument --------------------


def test_parse_argument_wellformed() -> None:
    text = (
        "PROBABILITY: 0.62\nCONFIDENCE: 0.55\nTHESIS: it happens\n"
        "KEY_POINTS:\n- alpha\n- beta\nSOURCES:\n- https://x.com\n"
    )
    arg = parse_argument(text, stance=AnalystStance.BULL)
    assert arg.stance is AnalystStance.BULL
    assert abs(arg.estimated_probability - 0.62) < 1e-9
    assert abs(arg.confidence - 0.55) < 1e-9
    assert arg.thesis == "it happens"
    assert arg.key_points == ("alpha", "beta")
    assert arg.cited_sources == ("https://x.com",)


def test_parse_argument_clamps_and_defaults() -> None:
    arg = parse_argument("PROBABILITY: 1.7\nTHESIS: x\n", stance=AnalystStance.BEAR)
    assert arg.estimated_probability == 1.0  # clamped from 1.7
    assert arg.confidence == 0.0  # missing -> 0.0
    arg2 = parse_argument("CONFIDENCE: 0.4\n", stance=AnalystStance.BEAR)
    assert arg2.estimated_probability == 0.5  # missing prob -> neutral prior
    assert abs(arg2.confidence - 0.4) < 1e-9
    assert arg2.thesis == ""
    assert arg2.key_points == ()


def test_parse_argument_bullets_stop_at_next_header() -> None:
    text = "THESIS: t\nKEY_POINTS:\n- kp1\n- kp2\nSOURCES:\n- https://s.com\n"
    arg = parse_argument(text, stance=AnalystStance.BULL)
    assert arg.key_points == ("kp1", "kp2")  # did not absorb the SOURCES url
    assert arg.cited_sources == ("https://s.com",)


# -------------------- system prompts --------------------


def test_system_prompt_differs_by_stance_and_embeds_format() -> None:
    swarm = AnalystSwarm(_FakeLLM())
    bull = swarm._system_prompt(AnalystStance.BULL)
    bear = swarm._system_prompt(AnalystStance.BEAR)
    assert "HIGHER" in bull and "LOWER" in bear
    assert bull != bear
    # The required output format is embedded in both.
    assert "PROBABILITY:" in bull and "PROBABILITY:" in bear


# -------------------- multi-round debate + history threading --------------------


def test_debate_two_rounds_threads_history() -> None:
    llm = _FakeLLM()
    transcript = asyncio.run(AnalystSwarm(llm, rounds=2).debate(_context()))

    assert len(llm.calls) == 4  # 2 rounds x 2 personas
    assert [r.number for r in transcript.exchanges] == [1, 2]
    # Final (transcript) args are the round-2 rebuttals; round-1 are openings.
    assert "rebuttal" in transcript.bull.thesis
    assert "rebuttal" in transcript.bear.thesis
    assert "opening" in transcript.exchanges[0].bull.thesis

    # History threading: each rebuttal prompt carries the OPPONENT's opening.
    bull_rebuttal = next(
        c for c in llm.calls
        if "BULL analyst" in c["system"] and "(rebuttal)" in c["prompt"]
    )
    assert "BEAR opening thesis" in bull_rebuttal["prompt"]
    bear_rebuttal = next(
        c for c in llm.calls
        if "BEAR analyst" in c["system"] and "(rebuttal)" in c["prompt"]
    )
    assert "BULL opening thesis" in bear_rebuttal["prompt"]


def test_debate_default_rounds_is_opening_plus_one_rebuttal() -> None:
    assert AnalystSwarm(_FakeLLM()).rounds == 2


def test_debate_single_round_has_no_rebuttal() -> None:
    llm = _FakeLLM()
    transcript = asyncio.run(AnalystSwarm(llm, rounds=1).debate(_context()))
    assert len(llm.calls) == 2
    assert len(transcript.exchanges) == 1
    assert all("(rebuttal)" not in c["prompt"] for c in llm.calls)


def test_debate_without_llm_raises() -> None:
    with pytest.raises(RuntimeError, match="LLMClient"):
        asyncio.run(AnalystSwarm(None).debate(_context()))


def test_invalid_rounds_rejected() -> None:
    with pytest.raises(ValueError, match="rounds"):
        AnalystSwarm(_FakeLLM(), rounds=0)
