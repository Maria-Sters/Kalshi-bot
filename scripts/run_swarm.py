"""Run the Polymarket LLM swarm end-to-end on the free, keyless stack.

Wires the real providers into the engine and evaluates a batch of active,
contested binary markets:

    PolymarketClient (Gamma)  -> DuckDuckGoSearchProvider (gatherer)
       -> AnalystSwarm + RiskManager (local Ollama)  -> sized decisions.

ANALYSIS ONLY: prints suggested positions; it places NO orders (Polymarket
order placement is not implemented). Sizing is paper Kelly on a notional
bankroll.

Requires a local Ollama server. Start your model first, e.g.:
    ollama run llama3        # or `ollama run phi3` - much faster on CPU

Per-market prior/swarm/edge rows are APPENDED to a CSV (default
data/swarm_runs/swarm_edges.csv), and each run prints an edge-distribution
summary. Pool many runs to build a 20+ sample and check for a systemic
Bull-lean (swarm consistently above the market prior).

Usage:
    # wide survey on a CPU-friendly model:
    uv run python scripts/run_swarm.py --model phi3
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from datetime import UTC, datetime
from pathlib import Path

from polymarket_swarm.client import PolymarketClient
from polymarket_swarm.engine import PolymarketSwarmEngine
from polymarket_swarm.intelligence import IntelligenceGatherer
from polymarket_swarm.models import SwarmConfig, SwarmDecision, TradeAction
from polymarket_swarm.providers import DuckDuckGoSearchProvider, OllamaLLMClient
from polymarket_swarm.risk import RiskManager
from polymarket_swarm.swarm import AnalystSwarm


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", default="llama3",
                   help="Ollama model tag. llama3 is the default; phi3/mistral are "
                        "much faster on CPU - use --model phi3 for wide surveys.")
    p.add_argument("--ollama-url", default="http://localhost:11434/v1")
    p.add_argument("--max-markets", type=int, default=20,
                   help="Max markets to evaluate (each = 1 search + ~5 local LLM "
                        "calls). Caps at however many pass the contested-band filter.")
    p.add_argument("--scan-limit", type=int, default=500,
                   help="API page size to scan for candidates before filtering.")
    p.add_argument("--out", default="data/swarm_runs/swarm_edges.csv",
                   help="CSV path; per-market prior/swarm/edge rows are APPENDED "
                        "(pool across runs to grow the sample). Pass '' to disable.")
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


_EDGE_LOG_FIELDS = [
    "run_utc", "market_id", "question", "prior", "swarm_prob",
    "edge", "action", "stake_usd", "rationale",
]


def _decision_row(run_utc: str, decision: SwarmDecision) -> dict[str, object]:
    """One CSV row capturing the prior vs swarm probability + sizing."""
    a = decision.assessment
    return {
        "run_utc": run_utc,
        "market_id": decision.market.market_id,
        "question": decision.market.question,
        "prior": round(a.market_implied_probability, 4),
        "swarm_prob": round(a.final_probability, 4),
        "edge": round(a.edge, 4),
        "action": a.action.value,
        "stake_usd": round(a.suggested_stake_usd, 2),
        "rationale": a.rationale,
    }


def _write_edge_log(path: Path, rows: list[dict[str, object]]) -> None:
    """Append rows to the edge-log CSV (header written once). Pooling many
    runs into one file is how the 20+ edge-distribution sample is built."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=_EDGE_LOG_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerows(rows)


def _edge_distribution(decisions: list[SwarmDecision]) -> dict[str, float]:
    """Signed edge (swarm - prior) summary. A persistently positive mean +
    `above` >> `below` is the signature of a systemic Bull-lean."""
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


def _print_report(decisions: list[SwarmDecision]) -> None:
    actionable = [d for d in decisions if d.assessment.action is not TradeAction.PASS]
    print("\n" + "=" * 74)
    print(f"SWARM RUN COMPLETE - {len(decisions)} evaluated, {len(actionable)} actionable")
    print("=" * 74)
    for decision in decisions:
        print(_format_decision(decision))
        print("-" * 74)
    dist = _edge_distribution(decisions)
    print("\nEDGE DISTRIBUTION (signed: swarm - prior):")
    print(f"  n:             {int(dist['n'])}")
    print(f"  mean edge:     {dist['mean_edge']:+.4f}   (persistently >0 => Bull-lean)")
    print(f"  mean |edge|:   {dist['mean_abs_edge']:.4f}")
    print(f"  swarm > prior: {int(dist['above'])}")
    print(f"  swarm < prior: {int(dist['below'])}")
    print(f"  swarm = prior: {int(dist['equal'])}")
    print(f"  actionable:    {int(dist['actionable'])}  (|edge| >= min-edge)")


async def _evaluate_all(
    engine: PolymarketSwarmEngine, markets: list,
) -> tuple[list[SwarmDecision], int]:
    """Evaluate each market, SKIPPING (not aborting) on a per-market error.

    A single flaky local-LLM call (transient Ollama hiccup, timeout) must not
    discard the whole survey - so failures are caught, logged, and counted,
    and the survivors are returned for persisting/reporting. Returns
    (decisions, failure_count).
    """
    decisions: list[SwarmDecision] = []
    failures = 0
    for i, market in enumerate(markets, start=1):
        print(f"[{i}/{len(markets)}] {market.question[:60]} ...", flush=True)
        try:
            decision = await engine.evaluate_market(market)
        except Exception as exc:  # one bad market != a failed run
            failures += 1
            print(f"        -> SKIPPED ({type(exc).__name__}: {str(exc)[:70]})",
                  flush=True)
            continue
        decisions.append(decision)
        a = decision.assessment
        print(f"        -> {a.action.value.upper()} "
              f"(swarm P={a.final_probability:.2f}, edge {a.edge:+.3f})", flush=True)
    return decisions, failures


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
        decisions, failures = await _evaluate_all(engine, markets)
        # Persist + report whatever SUCCEEDED, even if some markets failed -
        # a transient hiccup must not throw away the rest of the survey.
        if decisions and args.out:
            run_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            _write_edge_log(
                Path(args.out), [_decision_row(run_utc, d) for d in decisions],
            )
        _print_report(decisions)
        if decisions and args.out:
            print(f"\nEdge log appended -> {args.out}  "
                  f"(pool runs to grow the sample for the Bull-lean check).")
        if failures:
            print(f"\n{failures} market(s) skipped on errors - likely transient "
                  f"Ollama hiccups; re-run to fill them in.")
            if not decisions:
                print(f"Is the local Ollama server running? Try: ollama run "
                      f"{args.model}", file=sys.stderr)
        return 0 if decisions else 1
    except Exception as exc:  # fetch / setup failure (not a single market)
        print(f"\nRun failed (fetch/setup): {exc}", file=sys.stderr)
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
