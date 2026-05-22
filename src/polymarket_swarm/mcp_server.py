"""MCP server exposing the Polymarket swarm to an MCP client (e.g. Hermes).

A FastMCP stdio server with two tools:
  - `run_market_swarm(market_id, question, implied_yes_price)` — debate one
    agent-supplied market.
  - `run_topic_sweep(topic)` — debate every contested market in a niche and
    return the aggregate EDGE DISTRIBUTION.
Uses the free, keyless stack (DuckDuckGo + local Ollama), so it needs a
local server: `ollama run llama3`.

ANALYSIS ONLY: returns suggested paper allocations; it places no orders.

Tunable via env: OLLAMA_MODEL, OLLAMA_URL, SWARM_BANKROLL_USD, SWARM_ROUNDS,
SWARM_MAX_RESULTS, SWARM_MAX_MARKETS.

Run (stdio transport), or point an MCP client at this module:
    uv run python -m polymarket_swarm.mcp_server
"""
from __future__ import annotations

import logging
import os

from mcp.server.fastmcp import FastMCP

from polymarket_swarm.client import PolymarketClient
from polymarket_swarm.engine import PolymarketSwarmEngine, edge_distribution
from polymarket_swarm.intelligence import IntelligenceGatherer
from polymarket_swarm.models import BinaryMarket, SwarmConfig, SwarmDecision
from polymarket_swarm.providers import DuckDuckGoSearchProvider, OllamaLLMClient
from polymarket_swarm.risk import RiskManager
from polymarket_swarm.swarm import AnalystSwarm

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Config via env so an MCP client can tune without code edits.
_MODEL = os.environ.get("OLLAMA_MODEL", "llama3")
_OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434/v1")
_BANKROLL_USD = float(os.environ.get("SWARM_BANKROLL_USD", "1000"))
_ROUNDS = int(os.environ.get("SWARM_ROUNDS", "2"))
_MAX_RESULTS = int(os.environ.get("SWARM_MAX_RESULTS", "4"))
_MAX_MARKETS = int(os.environ.get("SWARM_MAX_MARKETS", "10"))  # cap a topic sweep

mcp = FastMCP("PolymarketSwarm")


def _build_engine(
    topic: str | None = None,
) -> tuple[PolymarketSwarmEngine, PolymarketClient, OllamaLLMClient]:
    """Construct the engine wired to the free providers. No network here.

    A fresh engine per call keeps the lazily-created HTTP clients bound to
    the active event loop; both are closed after the call. `topic` (when set)
    flows into the config so `run_once` fetches only that niche. The
    `PolymarketClient` is unused by single-market `evaluate_market` but the
    engine requires one.
    """
    config = SwarmConfig(
        bankroll_usd=_BANKROLL_USD, max_markets=_MAX_MARKETS, topic=topic,
    )
    client = PolymarketClient()
    llm = OllamaLLMClient(model=_MODEL, base_url=_OLLAMA_URL)  # shared swarm + judge
    engine = PolymarketSwarmEngine(
        client=client,
        gatherer=IntelligenceGatherer(DuckDuckGoSearchProvider(), max_results=_MAX_RESULTS),
        swarm=AnalystSwarm(llm, rounds=_ROUNDS),
        risk_manager=RiskManager.from_config(config, llm=llm),
        config=config,
    )
    return engine, client, llm


def _format_decision(market_id: str, decision: SwarmDecision) -> str:
    a = decision.assessment
    return (
        "--- SWARM ANALYSIS COMPLETE ---\n"
        f"Market: {market_id}\n"
        f"Market Prior P(YES):  {a.market_implied_probability:.2f}\n"
        f"Swarm Probability:    {a.final_probability:.2f}\n"
        f"Detected Edge:        {a.edge:+.2f}\n"
        f"Action:               {a.action.value.upper()}\n"
        f"Suggested Allocation: ${a.suggested_stake_usd:.2f} "
        f"(half-Kelly on a ${_BANKROLL_USD:,.0f} paper bankroll)\n"
        f"Adjudicator Rationale: {a.rationale or '(none)'}"
    )


async def _analyze_market(
    market_id: str, question: str, implied_yes_price: float,
) -> str:
    """Core tool logic (separated from the MCP decorator for testing)."""
    logger.info("MCP swarm analysis requested: %s", market_id)
    engine, client, llm = _build_engine()
    try:
        market = BinaryMarket(
            market_id=market_id,
            question=question,
            slug="",
            yes_price=implied_yes_price,
            no_price=1.0 - implied_yes_price,
            end_date_iso="",
        )
        decision = await engine.evaluate_market(market)
        return _format_decision(market_id, decision)
    except Exception as exc:
        logger.error("swarm execution failed: %s", exc)
        return (
            f"Error executing swarm analysis: {exc}. "
            f"Is the local Ollama server running? Try: ollama run {_MODEL}"
        )
    finally:
        await client.aclose()
        await llm.aclose()


@mcp.tool()
async def run_market_swarm(
    market_id: str, question: str, implied_yes_price: float,
) -> str:
    """Run a multi-agent Bull/Bear debate on a single Polymarket event.

    Args:
        market_id: Identifier for logging/labeling (any string).
        question: The market's YES/NO question (drives the web search).
        implied_yes_price: Current YES price in [0, 1] (the market prior).

    Returns the synthesized probability, captured edge, action, and a
    Kelly-sized PAPER allocation. Places no orders. Requires a local Ollama
    server (start it with `ollama run <model>`).
    """
    return await _analyze_market(market_id, question, implied_yes_price)


def _format_sweep(topic: str, decisions: list[SwarmDecision]) -> str:
    """Per-market calls + the aggregate EDGE DISTRIBUTION, as a string."""
    if not decisions:
        return (
            f"--- TOPIC SWEEP: {topic} ---\n"
            f"No contested markets matched this topic right now. Polymarket "
            f"niches are sparse; try a broader topic or rerun later."
        )
    dist = edge_distribution(decisions)
    lines = [
        f"--- TOPIC SWEEP: {topic} ---",
        f"{len(decisions)} contested market(s) evaluated "
        f"(half-Kelly on a ${_BANKROLL_USD:,.0f} paper bankroll).",
        "",
    ]
    for d in decisions:
        a = d.assessment
        lines.append(
            f"  {d.market.question[:64]}\n"
            f"    prior {a.market_implied_probability:.3f} -> swarm "
            f"{a.final_probability:.3f}  edge {a.edge:+.3f}  "
            f"{a.action.value.upper()}  ${a.suggested_stake_usd:.2f}"
        )
    lines += [
        "",
        "EDGE DISTRIBUTION (signed: swarm - prior):",
        f"  n={int(dist['n'])}  mean_edge={dist['mean_edge']:+.4f}  "
        f"mean|edge|={dist['mean_abs_edge']:.4f}",
        f"  swarm>prior={int(dist['above'])}  swarm<prior={int(dist['below'])}  "
        f"swarm=prior={int(dist['equal'])}  actionable={int(dist['actionable'])}",
    ]
    return "\n".join(lines)


async def _topic_sweep(topic: str) -> str:
    """Core topic-sweep logic (separated from the MCP decorator for testing)."""
    logger.info("MCP topic sweep requested: %s", topic)
    engine, client, llm = _build_engine(topic=topic)
    try:
        decisions = await engine.run_once()  # resilient: skips flaky markets
        return _format_sweep(topic, decisions)
    except Exception as exc:
        logger.error("topic sweep failed: %s", exc)
        return (
            f"Error running topic sweep for '{topic}': {exc}. "
            f"Is the local Ollama server running? Try: ollama run {_MODEL}"
        )
    finally:
        await client.aclose()
        await llm.aclose()


@mcp.tool()
async def run_topic_sweep(topic: str) -> str:
    """Run the swarm across every contested Polymarket market in a topic.

    Args:
        topic: Niche substring matched (case-insensitive) against each
            market's question/slug, e.g. "iran", "bitcoin", "election".

    Fetches the topic-filtered contested markets, runs the full Bull/Bear
    debate + adjudication on each (resilient - a flaky market is skipped),
    and returns a per-market summary plus the aggregate EDGE DISTRIBUTION
    (mean signed edge + swarm-vs-prior split). ANALYSIS ONLY - no orders.
    Requires a local Ollama server.
    """
    return await _topic_sweep(topic)


def main() -> None:
    """Run the server over stdio (blocks). `run()` owns the event loop."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
