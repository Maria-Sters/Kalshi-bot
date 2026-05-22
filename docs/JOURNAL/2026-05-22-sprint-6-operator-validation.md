# Sprint 6 — operator validation: first local-LLM runs, calibration holds, the Bull-lean question

**Date:** 2026-05-21 → 22 (Sprint 6, operator-validation phase)
**Commits:** `c943aa8` MCP server → `ead8975` Hermes integration guide → `e411819` wide-survey defaults + edge-distribution log. 1328 tests, ruff clean. Origin in sync.

The pipeline went from "fully built + tested" to "actually run end-to-end on a free, local, keyless stack." This entry covers the MCP/Hermes integration that closed Sprint 6's build, the first real runs on Ollama, and the one empirical finding that matters: **the adjudicator stays calibrated.**

---

## MCP + Hermes integration (closing the build)

- **`mcp_server.py` (`c943aa8`).** A FastMCP stdio server exposing one tool, `run_market_swarm(market_id, question, implied_yes_price)`, that runs the full debate + adjudication on an agent-supplied market. The operator pasted an MCP skeleton; verifying it against the real `mcp` package caught a live bug — the skeleton's `mcp.run_stdio_async()` is a *coroutine* called without `await`, so the server would never start. Correct entry is the synchronous `mcp.run(transport="stdio")`. Tool registration confirmed via `mcp.list_tools()`.
- **`docs/HERMES_INTEGRATION.md` (`ead8975`).** Verified `NousResearch/hermes-agent` supports custom OpenAI-compatible endpoints *and* MCP servers. The runbook: point Hermes' brain at local Ollama (`provider: custom`, `base_url: http://localhost:11434/v1`), and register our server under `mcp_servers:` with the full `uv` path + `uv run --directory <project>` (Hermes' MCP config has no `cwd` field) + a long `timeout` (one analysis ≈ 5 local LLM calls).

That's five pasted parallel reimplementations across Sprint 6 (two `LiveExecutionGuard`, two comparators, the free-stack monolith, the MCP skeleton) — every one declined in favor of integrating the *idea* into the tested architecture.

---

## First real runs (llama3, then phi3)

Operator-driven on Windows. The full path fired: real Polymarket discovery → DuckDuckGo gather → 2-round Bull/Bear debate → adjudication → Kelly sizing → printed + CSV-logged decisions, all on a local 8B/3.8B model with **no API keys**.

First run (llama3, 3 markets):

| Market | prior → swarm | edge | call |
|---|---|---|---|
| US×Iran peace deal by May'26 | 0.185 → 0.235 | +0.050 | PASS |
| US invade Iran before 2027 | 0.255 → 0.295 | +0.040 | PASS |
| France win 2026 World Cup | 0.179 → 0.205 | +0.025 | PASS |

### The headline win: calibration held

Every swarm probability is a **small, evidence-proportioned nudge** off the market prior — no wild swings to 0.05 or 0.95. The rationales are coherent and on-task ("Bull plausible but lacks concrete evidence; Bear more convincing"). A local model *followed* the adjudicator prompt's "update only as far as the evidence justifies; stay calibrated" instruction.

This is the **exact opposite of how the Kalshi B-prefix model died** — that one manufactured edges that weren't there and bled out OOS. Here the swarm correctly says "I can't beat the market" and declines. A system behaving sanely is the result.

### The honest caveats

- **All PASS (0 actionable).** Edges (+0.025…+0.050) sit at/under the 0.05 min-edge gate. On efficient, liquid markets that's *correct*, but it means the approach is inherently **low-frequency** — and we've never seen it commit to a trade, so alpha is unproven.
- **🟡 Possible Bull-lean.** All three swarm probs landed *above* the prior. Could be llama3 optimism, an architectural bias (the Bull persona winning adjudication by default), or just n=3 noise.
- **Thin evidence.** Every rationale noted "lacks concrete evidence" — either the DDG snippets are weak or the model isn't leveraging them.

---

## Tooling for the verdict: wide survey + edge log (`e411819`)

To answer the Bull-lean question with data instead of vibes, `run_swarm.py` gained: `--max-markets 20`, a `--model phi3` nudge (much faster on CPU), an appended `data/swarm_runs/swarm_edges.csv` (prior/swarm/edge per market), and an end-of-run **EDGE DISTRIBUTION** block (mean signed edge + swarm `>/=/<` prior counts).

A live probe surfaced a market-structure fact: with the contested band `[0.15,0.85]` + `liq ≥ $5k`, **only ~6 markets qualify at any moment** (scanning 200 vs 500 returns the same 6). So the survey is naturally low-frequency — the 20+ sample must be **pooled across runs/days**, keeping strict (reliable) priors rather than loosening liquidity and polluting the priors with thin-market noise (the wide-spread trap that bit Kalshi). The phi3 rerun is the cross-model check: if phi3 *also* leans Bull, the bias is architectural (prompt-fixable); if balanced, the llama3 lean was model-specific.

---

## Lessons

1. **Calibration is the right first bar, and it passed.** Before "is it profitable," the question is "does it hallucinate edges?" — the failure mode that killed Kalshi. It doesn't; it stays anchored to the prior. That earns the right to ask the harder question.
2. **Operator UX is part of the system.** The first runs hit three avoidable walls: the `ollama run` `>>>` prompt is the model *chat*, not a shell; `uv` isn't on PowerShell's PATH (needs the absolute path); the script must run from the project dir (or `uv run --directory`). Worth a one-page operator README next.
3. **Verdict so far: infra ✅, calibration ✅, alpha ❓.** The honest status. A genuinely healthier starting point than any Kalshi thesis reached — but a starting point. The edge-distribution pool, then a swarm-calibration study (swarm prob vs realized outcomes, the `diagnose_decay` analog), are what would actually prove or bury it.
