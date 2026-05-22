"""Run the Polymarket LLM swarm end-to-end on the free, keyless stack.

Wires the real providers into the engine and evaluates a batch of active,
contested binary markets:

    PolymarketClient (Gamma)  -> DuckDuckGoSearchProvider (gatherer)
       -> AnalystSwarm + RiskManager (local Ollama)  -> sized decisions.

ANALYSIS ONLY: prints suggested positions; it places NO orders (Polymarket
order placement is not implemented). Sizing is paper Kelly on a notional
bankroll.

Requires a local Ollama server. Start your model first, e.g.:
    ollama run llama3

Usage:
    uv run python scripts/run_swarm.py --max-markets 3 --model llama3
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from polymarket_swarm.client import PolymarketClient
from polymarket_swarm.engine import PolymarketSwarmEngine
from polymarket_swarm.intelligence import IntelligenceGatherer
from polymarket_swarm.models import SwarmConfig, SwarmDecision, TradeAction
from polymarket_swarm.providers import DuckDuckGoSearchProvider, OllamaLLMClient
from polymarket_swarm.risk import RiskManager
from polymarket_swarm.swarm import AnalystSwarm


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", default="llama3", help="Ollama model tag (llama3/mistral/phi3).")
    p.add_argument("--ollama-url", default="http://localhost:11434/v1")
    p.add_argument("--max-markets", type=int, default=3,
                   help="Markets to evaluate (each = 1 search + ~5 local LLM calls).")
    p.add_argument("--scan-limit", type=int, default=200,
                   help="API page size to scan for candidates before filtering "
                        "(must exceed --max-markets when the band is tight).")
    p.add_argument("--min-liquidity-usd", type=float, default=5_000.0)
    p.add_argument("--min-yes-price", type=float, default=0.15)
    p.add_argument("--max-yes-price", type=float, default=0.85)
    p.add_argument("--rounds", type=int, default=2, help="Debate rounds (opening + rebuttals).")
    p.add_argument("--max-results", type=int, default=4, help="Search results per market.")
    p.add_argument("--bankroll-usd", type=float, default=1_000.0)
    p.add_argument("--kelly-multiplier", type=float, default=0.5)
    p.add_argument("--max-kelly-fraction", type=float, default=0.25)
    p.add_argument("--min-edge", type=float, default=0.05)
    return p.parse_args(argv)


def _config_from_args(args: argparse.Namespace) -> SwarmConfig:
    return SwarmConfig(
        max_markets=args.max_markets,
        scan_limit=args.scan_limit,
        min_liquidity_usd=args.min_liquidity_usd,
        min_yes_price=args.min_yes_price,
        max_yes_price=args.max_yes_price,
        bankroll_usd=args.bankroll_usd,
        kelly_multiplier=args.kelly_multiplier,
        max_kelly_fraction=args.max_kelly_fraction,
        min_edge=args.min_edge,
    )


def _build_engine(
    args: argparse.Namespace,
) -> tuple[PolymarketSwarmEngine, PolymarketClient, OllamaLLMClient]:
    """Construct the engine wired to the free providers. No network here."""
    config = _config_from_args(args)
    client = PolymarketClient()
    # One Ollama client shared by the swarm + the adjudicator (stateless per call).
    llm = OllamaLLMClient(model=args.model, base_url=args.ollama_url)
    engine = PolymarketSwarmEngine(
        client=client,
        gatherer=IntelligenceGatherer(
            DuckDuckGoSearchProvider(), max_results=args.max_results,
        ),
        swarm=AnalystSwarm(llm, rounds=args.rounds),
        risk_manager=RiskManager.from_config(config, llm=llm),
        config=config,
    )
    return engine, client, llm


def _format_decision(decision: SwarmDecision) -> str:
    a = decision.assessment
    return (
        f"  {decision.market.question[:72]}\n"
        f"    prior {a.market_implied_probability:.3f} -> swarm "
        f"{a.final_probability:.3f}   edge {a.edge:+.3f}   "
        f"{a.action.value.upper()}   stake ${a.suggested_stake_usd:,.2f}\n"
        f"    rationale: {a.rationale[:140]}"
    )


def _print_report(decisions: list[SwarmDecision]) -> None:
    actionable = [d for d in decisions if d.assessment.action is not TradeAction.PASS]
    print("\n" + "=" * 74)
    print(f"SWARM RUN COMPLETE - {len(decisions)} evaluated, {len(actionable)} actionable")
    print("=" * 74)
    for decision in decisions:
        print(_format_decision(decision))
        print("-" * 74)


async def run(args: argparse.Namespace) -> int:
    engine, client, llm = _build_engine(args)
    try:
        print(
            f"Fetching active contested markets "
            f"(YES in [{args.min_yes_price}, {args.max_yes_price}], "
            f"liq >= ${args.min_liquidity_usd:,.0f})..."
        )
        candidates = await client.fetch_active_markets(
            limit=args.scan_limit,
            min_liquidity_usd=args.min_liquidity_usd,
            min_yes_price=args.min_yes_price,
            max_yes_price=args.max_yes_price,
        )
        markets = candidates[: args.max_markets]
        if not markets:
            print("No markets matched the filters. Widen the band or lower min-liquidity.")
            return 0
        print(f"  {len(markets)} to evaluate via Ollama '{args.model}' "
              f"({args.rounds}-round debate each). This can take a few minutes...\n")
        decisions: list[SwarmDecision] = []
        for i, market in enumerate(markets, start=1):
            print(f"[{i}/{len(markets)}] {market.question[:60]} ...", flush=True)
            decision = await engine.evaluate_market(market)
            decisions.append(decision)
            a = decision.assessment
            print(f"        -> {a.action.value.upper()} "
                  f"(swarm P={a.final_probability:.2f}, edge {a.edge:+.3f})", flush=True)
        _print_report(decisions)
        return 0
    except Exception as exc:  # surface a friendly hint for the common case
        print(f"\nRun failed: {exc}", file=sys.stderr)
        print(f"Is the local Ollama server running? Try:  ollama run {args.model}",
              file=sys.stderr)
        return 1
    finally:
        await client.aclose()
        await llm.aclose()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(_parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
