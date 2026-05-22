# Sprint 6 — Polymarket multi-agent LLM swarm (scaffold → end-to-end runnable)

**Date:** 2026-05-21 (Sprint 6 kickoff)
**Commits:** `e6bf56c` → `6730a52` (8 commits). 1320 tests passing, ruff clean. New self-contained package `src/polymarket_swarm/`, independent of the Kalshi `phantom` package.

After four exhausted Kalshi theses (Type 1, Type 2, passive arb, and B-prefix alpha — the last one calibrated-but-edgeless OOS), the pivot is qualitative, not quantitative: a swarm of LLM personas debates each Polymarket market grounded in real-time intelligence, and a risk manager adjudicates the debate into a calibrated probability + Kelly-sized position. This entry covers the whole arc — scaffold to a fully runnable pipeline on a **free, keyless stack** — and the discipline that kept it honest.

---

## The architecture (one module per component)

Scaffolded first (`e6bf56c`) as five components behind clean dataclasses and two `Protocol` seams, so the data flow could be reviewed before any integration:

    PolymarketClient (Gamma) → IntelligenceGatherer (SearchProvider)
      → AnalystSwarm (LLMClient) → RiskManager → PolymarketSwarmEngine

Data flows as immutable dataclasses: `BinaryMarket → MarketContext → DebateTranscript → RiskAssessment → SwarmDecision`. The two seams — `SearchProvider` and `LLMClient` — are the whole reason the build could proceed without keys: every component was implemented and tested against fakes, with the concrete vendor adapters deferred.

---

## Build order, each verified against reality

- **`PolymarketClient` (`34e2ead`).** Before writing it, probed the live Gamma API: `/markets` returns a list, `/markets/{id}` a single object, and `outcomes`/`outcomePrices`/`clobTokenIds` are **JSON-encoded strings**, not arrays. YES/NO mapped by *label*, not position. Mock-transport tests + a live smoke (8 real markets parsed).
- **Uncertainty band (`9d2d183`).** The live data taught us that ordering by volume surfaces near-resolved longshots ("Will Jesus return before 2027?" yes 0.018). A Bull/Bear debate over a 0.01 lock is wasted compute, so `SwarmConfig` added a `[0.15, 0.85]` band; the live smoke confirmed it narrows the top markets to contested geopolitics.
- **`IntelligenceGatherer` (`721529a`)** — query construction + result packaging against the `SearchProvider` protocol, fake-tested, no key.
- **`AnalystSwarm` (`25fc95a`)** — the multi-round debate: round 1 openings, round 2 rebuttals where each persona is handed the opponent's *prior* argument (symmetric — neither sees the other's current round). A deterministic, tolerant parser reads `PROBABILITY/CONFIDENCE/THESIS/KEY_POINTS/SOURCES` out of the reply.
- **`RiskManager` adjudicator (`277f88f`)** — a neutral adjudicator prompt collapses the transcript into one calibrated P(YES); a malformed reply falls back to the market prior → zero edge → PASS, so a bad LLM reply never invents an edge. The Kelly sizing (price-aware `(p−price)/(1−price)`, fractional, capped) was already implemented + now fully tested.

---

## The unlock: a free, keyless stack (`f4925bc`)

The deferred adapters needed paid keys (Tavily, Anthropic) — until the operator pointed at **DuckDuckGo + local Ollama**. That removed the blocker entirely:

- **`DuckDuckGoSearchProvider`** — the keyless `ddgs` package; the synchronous `DDGS().text()` runs in `asyncio.to_thread`. **Live-verified** against `ddgs` 9.x (real Iran-market sources).
- **`OllamaLLMClient`** — async POST to a local Ollama server's OpenAI-compatible endpoint; strips `<think>` blocks so reasoning models can't leak a stray number into the parsers. Implemented against the documented API + mock tests (can't run a local server in-session; the operator smokes it).

Both are thin adapters into the *existing tested* swarm/gatherer/risk — no logic changed, the correct Kelly + robust parsers stayed.

---

## The entry point + the bug the smoke caught (`6730a52`)

`scripts/run_swarm.py` wires the free stack into the engine and evaluates a batch of contested markets with per-market progress. Running it with no Ollama immediately surfaced a real discovery bug: `--max-markets 1` returned "no markets". Cause: `fetch_active_markets`' `limit` is the API *page size*, but the binary/liquidity/band filters run client-side — so fetching 1 market got the single top-volume longshot, which the band dropped. **Fix:** decoupled `SwarmConfig.scan_limit` (page to scan, default 200) from `max_markets` (results to evaluate); the engine slices filtered survivors down. Re-run: scans 200 → surfaces "US × Iran permanent peace deal" (in-band) → live DDG gather → fails cleanly at Ollama with a start-your-server hint. Everything up to the local LLM is live-validated.

---

## Lessons

1. **Verify every external API before coding it.** Gamma's JSON-string fields and the `ddgs` 9.x shape were both confirmed with a live probe first. This is the same lesson the Kalshi Coinbase loader taught — mocks are necessary, not sufficient.
2. **Integrate the idea, not the paste.** The operator pasted parallel reimplementations *four* times (two `LiveExecutionGuard`, two A/B comparators, one free-stack monolith). Each had a good idea (human-gated arming; a read-only comparator; free providers) wrapped around code that conflicted with the tested architecture or shipped real bugs — the monolith's Kelly used an even-money `b=1` that ignores the entry price (→ $0 on a +EV trade) and a regex that grabs the first number in the prose. Every time, the right move was to extract the idea and implement it properly into the verified package. The free-stack paste was the most valuable: its *idea* (DDG + Ollama) became `providers.py`.
3. **A `Protocol` seam lets you build the hard part without the keys.** Implementing every component against `SearchProvider`/`LLMClient` fakes meant the entire pipeline was tested and runnable before a single credential existed; the adapters were a thin, late, swappable layer.
4. **Live smokes earn their keep even when they "fail".** The no-Ollama run failed by design — and caught the `scan_limit` discovery bug that no mock would have.
