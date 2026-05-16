# Sprint 4 — Real Kalshi Reconciliation & Dry-Run Readiness

> **STATUS: ✅ CLOSED 2026-05-16.** Sprint 4 acceptance #2 satisfied (strict reading) on real Kalshi data via a Day 8 universe pivot to **KXBTC15M**. Full close-out + lessons learned in [`docs/RETROS/sprint-4.md`](../RETROS/sprint-4.md). Tagged as `sprint-4-complete`. This file is preserved as the planning record; outcome lives in the retro.

**Started:** 2026-06-11 (Day 1, planned)
**Length:** 10 working days
**Goal:** Replace the hybrid (real BTC + synth Kalshi book) backtest with **real Kalshi orderbook data**; reconcile against the Sprint 3 hybrid winner; wire the Sprint 1 live pool into the Sprint 2 strategy event stream; clear the security backlog. By end of Sprint 4, the system is dry-run-ready on demo; Sprint 5 is the first $50 live launch.

## What Sprint 3 leaves behind for Sprint 4

From `docs/RETROS/sprint-3.md` open issues:

1. **No real Kalshi historical data.** Sprint 3 used real BTC + synthesized Kalshi book. Sprint 4's first deliverable is real Kalshi data.
2. **Hybrid PnL is honest-but-optimistic.** 97% win / sharpe 45 inflated by synth-book's lack of microstructure. Expected real-Kalshi compression: 30–60% PnL reduction, sharpe drop to 1–5 range.
3. **`backfill_kxbtc.py` redesign needed.** Sprint 1's script enumerates `status="open"` markets only. Sprint 4 redesigns it to enumerate `status=settled` AND query `/historical/markets` for older markets.
4. **`pool.py` ↔ strategy event-stream adapter** unbuilt. Live pool produces `AcceptedTick`; strategy consumes `Tick`/`WindowOpen`/`WindowClose`.
5. **Risk validator wired up.** Sprint 2 ships as pass-through stub.
6. **Ladder calibration** on real data.
7. **Sprint 1 backlog: PEM zeroization (M1), TLS cert pinning (H3)** must clear before Sprint 5 live launch.
8. **Live integration acceptance run** for Sprint 1 — still operator-driven; closes `sprint-1-complete`.

---

## Kalshi API research (from 2026-06-10 pre-flight)

The Kalshi OpenAPI spec at `https://docs.kalshi.com/openapi.yaml` (grep-confirmed) documents:

- **`GET /markets`** — `status` parameter accepts `unopened`, `open`, `closed`, `settled` (empty = all). The "historical cutoff" excludes settled markets older than ~90 days; those are only available via `/historical/markets`.
- **`GET /historical/markets`** — paginated via `cursor`; filterable by `series_ticker`, `tickers`, `event_ticker`. Response schema matches the regular `/markets` response (`GetMarketsResponse`), so we can reuse parsing.
- **`GET /historical/cutoff`** — returns `market_settled_ts` and `trades_created_ts`. Sprint 1's `HistoricalRouter` hardcodes a 90-day default; Sprint 4 should query this endpoint dynamically.

The existing `HistoricalRouter` in `phantom/kalshi/historical.py` already routes trade queries across the cutoff. Sprint 4 needs an **analogous router for market enumeration** — call it `HistoricalMarketsRouter` — that walks `/markets?status=settled` for the recent window AND paginates `/historical/markets` for older markets.

---

## Architecture (provisional, may refine after Day 1 implementation)

```
src/phantom/kalshi/
├── discovery.py                      # Sprint 1; extend with list_settled_markets + list_historical_markets
├── historical.py                     # Sprint 1; extend with HistoricalMarketsRouter + get_historical_cutoff
└── ...

src/phantom/backtest/loaders/
├── kalshi_trades.py                  # NEW Day 3: BacktestWindow.from_kalshi_db(connection, ticker, ...)
└── parquet_recorder.py               # NEW Day 4: BacktestWindow.from_parquet(directory, ticker, ...)

src/phantom/execution/
└── risk_validator.py                 # Sprint 2 stub; Day 7 enforces size + per-day loss caps

src/phantom/live/                     # NEW Day 6: pool ↔ strategy adapter
├── __init__.py
└── adapter.py                        # AcceptedTick → Tick/WindowOpen/WindowClose event stream

scripts/
├── backfill_kxbtc.py                 # Day 1-2 REDESIGN (settled-market enumeration)
├── sweep_type1.py                    # Sprint 3; Day 8 adds --kalshi-real flag
└── ... existing scripts unchanged
```

---

## Story backlog (12 stories)

| ID | Story | Est | Day | Status |
|---|---|---|---|---|
| S4-1 | Kalshi market enumeration: `list_settled_markets` + `list_historical_markets` + `HistoricalMarketsRouter` + `get_historical_cutoff` | 1d | 1-2 | pending |
| S4-2 | Redesigned `backfill_kxbtc.py`: enumerate all settled KXBTC + per-ticker trade backfill via existing `HistoricalRouter` | 1d | 1-2 | pending |
| S4-3 | First real Kalshi pull (operator-driven): populate `data/kxbtc.duckdb` with N months of real KXBTC data | 0.5d | 3 | pending |
| S4-4 | `BacktestWindow.from_kalshi_db` — build hybrid-shaped windows from real Kalshi trades + Binance BTC reference | 1d | 3 | pending |
| S4-5 | `BacktestWindow.from_parquet` — read Sprint 1 recorder output | 1d | 4 | pending |
| S4-6 | Mid-sprint check: 8/8 + real-Kalshi midcheck distribution sanity | 0.5d | 5 | pending |
| S4-7 | `pool.py` ↔ strategy event-stream adapter: `AcceptedTick` → `Tick`/`WindowOpen`/`WindowClose` | 1d | 6 | pending |
| S4-8 | Risk validator enforces size + per-day loss caps | 0.5d | 7 | pending |
| S4-9 | Real-Kalshi sweep + reconciliation vs hybrid Sprint 3 winner | 1d | 8 | pending |
| S4-10 | Ladder calibration on real Kalshi (stretch); Sprint 1 backlog clear (PEM zeroization M1 + TLS pinning H3) | 1d | 9 | pending |
| S4-11 | Strategy notebook refresh + Sprint 4 retro | 0.5d | 10 | pending |
| S4-12 | Tag `sprint-4-complete` | 0.25d | 10 | pending |

---

## Day-by-day schedule

**Day 1-2:** Market enumeration + backfill redesign.
- Extend `phantom/kalshi/discovery.py`: `list_settled_markets(series_ticker, *, limit, since_ms)` and `list_historical_markets(series_ticker, *, cursor, limit)`. Both wrap the existing REST `_request` with status/cursor parameters.
- Extend `phantom/kalshi/historical.py`: `get_historical_cutoff()` returns `(market_settled_ts, trades_created_ts)` from `GET /historical/cutoff`. `HistoricalMarketsRouter` calls `list_settled_markets` for recent + `list_historical_markets` for older, merging into a single tuple deduped by ticker.
- Rewrite `scripts/backfill_kxbtc.py`: enumerate ALL historical settled KXBTC markets via the router; for each, call existing `HistoricalRouter.get_trades(...)`. Resumable via existing `backfill_progress` table. Tests against in-memory DuckDB + `httpx.MockTransport`.

**Day 3:** First real Kalshi pull (operator-driven) — verify the redesigned backfill actually produces trades. Operator runs `uv run python scripts/backfill_kxbtc.py --months 3 --db data/kxbtc.duckdb`. Sprint 4 work continues with whatever data lands; Sprint 5 may extend the range. Also: ship `BacktestWindow.from_kalshi_db(connection, ticker, time_range, binance_db)` — joins real Kalshi trades with the Binance BTC reference from Sprint 3's cache.

**Day 4:** Parquet loader for live-recorder data. `BacktestWindow.from_parquet(directory, ticker, time_range)` reads Sprint 1's `ParquetRecorder` output (hive-partitioned by date/market). Each `AcceptedTick` becomes one `TickPoint`. Tests against fake Parquet files + the hybrid generator pattern.

**Day 5:** Mid-sprint check. 8-scenario suite still 8/8 (regression). Run `sweep_type1.py --kalshi-real --start ... --end ...` against the Day 3 backfill — should produce sensible decision distribution (entries + skips). If real Kalshi data produces zero entries, gates need tuning before Day 8.

**Day 6:** `pool.py` ↔ strategy event-stream adapter. New package `phantom/live/` with `adapter.py`. Subscribes to Pool's output, translates each `AcceptedTick` into the appropriate strategy event (`WindowOpen` on first tick of a new market, `Tick` for subsequent ticks, `WindowClose` after `window_close_at`). Tests against `FakeWS` from Sprint 1's fixtures.

**Day 7:** Risk validator enforcement. Sprint 2 ships `risk_validator.py` as pass-through. Sprint 4 adds: max contracts per entry, max contracts per day, max loss per day (in cents). Strategy actions flow through `RiskValidator.validate(action)` before reaching the runner. Rejected actions emit `NoOp(reason="risk_*")` and a structured log.

**Day 8:** Real-Kalshi sweep + reconciliation. Extend `scripts/sweep_type1.py` with `--kalshi-real` (parallel to `--hybrid`) that loads from the Kalshi cache. Run wide grid against the Day 3 backfill range. Document: chosen config, win-rate vs hybrid, mean-PnL vs hybrid, OOS verdict, cohort-gate verdict. Expected: PnL compression 30–60%, sharpe drop to 1–5 range. If compression is larger, gate parameters need tightening.

**Day 9:** Sprint 1 backlog cleanup + ladder calibration (stretch).
- **PEM zeroization (M1)** — after loading the Kalshi private key, zero the bytes via `ctypes.memset`. Test the in-memory layout.
- **TLS cert pinning (H3)** — pin Kalshi's TLS certificate fingerprint at the httpx layer. Reject mismatched certs. Test against a self-signed cert (should reject).
- **Ladder calibration (stretch)** — if Day 8's real-Kalshi sweep results suggest staggered exits matter, add `exit_ladder` dimensions to the sweep grid and find a shape that beats single-exit on real data. If single-exit holds up, document and defer ladder calibration to Sprint 5.

**Day 10:** Strategy notebook refresh — replace Sprint 3 hybrid numbers with Sprint 4 real-Kalshi numbers. Sprint 4 retro. Tag `sprint-4-complete`.

---

## Acceptance criteria

1. **Real Kalshi backfill produces a non-trivial cache.** `data/kxbtc.duckdb` contains real trades for at least 3 months of KXBTC settled markets (operator-driven; Day 3 verifies).
2. **Real-Kalshi sweep produces a winner that clears both gates.** OOS-degradation ≤20% AND `worst_cohort_floor` passes at a real-data-calibrated floor.
3. **Reconciliation between Sprint 3 hybrid and Sprint 4 real-Kalshi documented.** Differences in PnL, sharpe, win-rate, and cohort distribution explicitly compared and explained.
4. **Live pool ↔ strategy adapter passes a 1-hour acceptance run** against demo Kalshi. Operator-driven; closes Sprint 1's `sprint-1-complete` tag.
5. **Risk validator rejects at least one synthetic test case** (e.g., a 10K-contract entry on a 1K-contract limit) and emits the right `NoOp` reason.
6. **PEM zeroization and TLS pinning shipped + tested.**
7. **8-scenario regression suite stays 8/8 green.**
8. **Sprint 2 + Sprint 3 tests all stay green.** 674 tests minimum at sprint end (likely 700+ with new Sprint 4 tests).

---

## Hard rules carried from playbook + Sprints 1-3

- No market orders. Limit-only with spread tolerance.
- Strategy code forbidden from `asyncio`, `time`, `kalshi.*` imports — contract test enforces.
- No global state. Strategy IS the state machine.
- Every skip has a reason.
- Entry price math is a gate, not advice.
- Daily journal entry under `docs/JOURNAL/`.
- **No commits without user permission.**
- **Cohort-stability is a deployment gate, not a preference** (Sprint 3).
- **Real-data is not the only source** — synthetic tests stay green (Sprint 3).
- **Loaders tested against in-memory DuckDB / fake REST** (Sprint 3).

### Sprint 4 new hard rules

- **Backtest-to-live divergence ≤3% on demo.** Sprint 4 reconciliation must prove the strategy on real-Kalshi backtest matches a 1-hour live-pool run within 3% PnL. Above that, investigation required before Sprint 5.
- **Risk validator on every action.** Sprint 4 onward, no strategy action reaches the live runner without `RiskValidator.validate` returning OK.
- **No live trade without dry-run.** Sprint 5's $50 live launch requires a Sprint 4 dry-run on demo to clear.

---

## Risks

| Risk | Mitigation |
|---|---|
| Kalshi `/historical/markets` returns unexpected schema (the OpenAPI spec excerpt was partial) | Day 1 tests against `httpx.MockTransport` with both shapes the spec hints at; Day 3 operator-driven pull exercises the real endpoint and surfaces deltas |
| Real-Kalshi backfill takes "hours of API calls" as Sprint 1 warned | Default `--months 3` for Day 3 verification. Larger pulls happen overnight via the resumable `backfill_progress` table. Sprint 1's backfill design is correct; only the enumeration was broken. |
| Real-Kalshi sweep produces zero winners (gates too tight) | Document honestly; tighten/loosen gate params; consider Type 2 multi-signal architecture per Sprint 3's external-inspiration notes |
| Live-pool adapter introduces latency mismatches vs backtest | Day 6 acceptance test compares one window's worth of live-pool events vs the same window from backfill — should produce identical event sequences |
| Sprint 1 backlog items (PEM zeroization, TLS pinning) reveal architectural issues | If either is more than 1-day work, defer the deeper part to Sprint 5 and document minimum-viable in Day 9 |
| Ladder calibration on real data shows ladder underperforms single-exit | Document honestly and defer the ladder dimension to Sprint 5. Don't force a ladder shape if data doesn't support it. |

---

## What carries into Sprint 5

Sprint 5 is **the first $50 live launch.** Sprint 4 leaves Sprint 5:

1. **Real-Kalshi-validated production config** (subject to passing both gates on real data).
2. **Live-pool ↔ strategy adapter** ready to drive live order flow.
3. **Risk validator enforcing limits.** Sprint 5 may tighten the limits but doesn't change the wiring.
4. **PEM zeroization + TLS pinning** shipped — required for live trading.
5. **Backtest-to-live reconciliation** within 3% on demo — Sprint 5 validates the same on prod.

Sprint 5 then ships:
1. **$50 live demo run** with the production config, all gates active.
2. **Live trade journaling** — every entry, exit, skip recorded with full context.
3. **Daily PnL reconciliation** vs backtest expectations.
4. **Stop-loss + circuit breakers** — kill switch if daily loss > $X or if backtest-to-live divergence > 3%.

---

## Bottom line

Sprint 4 is the bridge from "good on backtest" to "ready for live." Every existing piece of the pipeline gets exercised against real Kalshi data for the first time. The biggest unknown is the gap between hybrid PnL and real-Kalshi PnL — Sprint 3 set the expectation that compression will be 30–60%; Sprint 4 measures it.

If real-Kalshi numbers hold up (profitable, both gates pass), Sprint 5 launches with confidence. If they don't, Sprint 4 produces a calibrated retro with actionable next steps — either gate tightening, a Type 2 strategy variant, or a sprint extension.

Tag `sprint-4-complete` on the Day 10 commit once the strategy notebook + retro + dry-run acceptance are complete.
