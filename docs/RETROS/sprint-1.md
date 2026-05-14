# Sprint 1 Retro — Data Layer

**Sprint window:** 2026-05-14 → 2026-05-20 (Days 1-10)
**Status:** Code-complete. 1-hour live acceptance run pending operator execution.
**Headline:** All 6 WebSocket pool layers, plus parallel tick recorder, plus historical routing, plus dynamic discovery — composed into one `Pool` orchestrator and tested across 282 unit/integration tests.

---

## What shipped

### Pool architecture (the core deliverable)

```
src/phantom/kalshi/pool/
├── __init__.py        # public exports
├── config.py          # PoolConfig with cross-field validation
├── conn.py            # ConnectionState + ManagedConnection
├── dashboard.py       # render_dashboard + run_dashboard (text TUI stopgap)
├── dedupe.py          # SeqDedupe — bounded OrderedDict, FIFO eviction
├── filters.py         # L4 first_tick_skip, L3 stale_tick_guard, L1 evaluate_warmup_gate
├── frame.py           # Frame, AcceptedTick, Rejected, RejectionReason
├── metrics.py         # EMA helpers, record_tick
├── pool.py            # Pool — composes everything
├── reaper.py          # Reaper — L2 spawn + L6 cull controller
├── recorder.py        # ParquetRecorder — dedicated thread pool, atomic rename
└── startup.py         # L5 staggered_startup with injectable sleeper
```

| Layer | Where | Tests |
|---|---|---|
| **L1** Warmup & Quality Gate | `filters.evaluate_warmup_gate` (pure function) | `test_pool_filters.py` |
| **L2** Dynamic Spawning + dedupe | `dedupe.SeqDedupe` + `reaper.Reaper` + `Pool.execute_decision` | `test_pool_dedupe.py`, `test_pool_reaper.py` |
| **L3** Stale Tick Guard | `filters.stale_tick_guard` (pure function) | `test_pool_stale_guard.py` |
| **L4** First-Tick Skip | `filters.first_tick_skip` (mutates `ConnectionState`) | `test_pool_filters.py` |
| **L5** Staggered Startup | `startup.staggered_startup` (injectable sleeper) | `test_pool_startup.py` |
| **L6** Anti-Jitter Reaper | `metrics.record_tick` EMAs + `reaper.Reaper.select_victims` | `test_pool_metrics.py`, `test_pool_reaper.py` |

### Supporting infrastructure

- `src/phantom/logging.py` — structlog config, TTY-aware renderer, contextvars merging
- `src/phantom/clock.py` — `check_clock_drift` against Kalshi's Date header
- `src/phantom/kalshi/discovery.py` — runtime market discovery (C-11)
- `src/phantom/kalshi/historical.py` — `HistoricalRouter` for 90-day cutoff routing
- `scripts/backfill_kxbtc.py` — resumable DuckDB backfill
- `scripts/live_pool_integration.py` — Day 10 integration runner

### Phase 0 carry-over backlog — all 11 cleared

```
C-1   structlog                        ✅ Day 2
C-2   NTP-sync                         ✅ Day 5
C-3   httpx pool limits                ✅ Day 2
C-4   __repr__ redaction               ✅ Day 2
C-5   error body scrub                 ✅ Day 2
C-6   wire-format fixture              ✅ Day 5
C-7   percent-path test                ✅ Day 5
C-8   .gitignore extras                ✅ Day 1
C-9   .env.example placeholder         ✅ Day 1
C-10  explicit verify=True/ssl=True    ✅ Day 1
C-11  dynamic ticker discovery         ✅ Day 9
```

---

## Metrics

| Metric | Start | End | Delta |
|---|---:|---:|---:|
| Tests passing | 23 | **282** | +259 |
| Source files (`src/`) | 4 | 18 | +14 |
| Test files | 2 | 16 | +14 |
| Scripts | 1 | 3 | +2 |
| Docs (JOURNAL/RETROS/SPRINTS) | 1 | 11 | +10 |
| Git commits | 3 | ~13 | +10 |
| Sprint days | 0 | 10 | +10 |
| Phase 0 carry-overs cleared | 0 | 11 | +11 |
| Pool layers shipped | 0 | 6 | +6 |
| Dependencies added | 0 | 2 (pyarrow, duckdb) | +2 |

Per-day test growth:

```
Day 0  (Phase 0)   23 tests
Day 1               69  (+46)
Day 2               88  (+19)
Day 3-4            137  (+49)
Day 5              172  (+35)
Day 6-7            206  (+34)
Day 8              228  (+22)
Day 9              273  (+45)
Day 10             282  (+9)   ← you are here
```

---

## What surprised

1. **`@dataclass(slots=True)` + custom `__init__` is silently broken.** First hit in `ManagedConnection` Day 3-4, second time in dynamic backfill-module import on Day 9. The slot generation only allocates slots for declared fields; setting undeclared attrs via custom `__init__` fails. Fix: drop `@dataclass`, use a plain class with explicit `__slots__`. Lesson permanently learned.

2. **Live demo surfaces things unit tests can't.** Phase 0's smoke surfaced three issues invisible to mocks: `time_in_force=GTC` rejected (Kalshi `oneof` validation), `400 insufficient_balance` not HTTP 402, daily-stale ticker default. Sprint 1's unit tests are excellent at catching regressions in the filter chain; they're useless at catching the next "Kalshi changed an enum" surprise. The Day 10 live integration test is the only insurance against that class of bug.

3. **Code Reviewer's L1 finding was the bug I would have shipped.** Day 1's first cut of `evaluate_warmup_gate` treated frames with no observable mid as "no jump" — passing the gate. That's exactly the stale-feed signal the gate exists to catch. The Code Reviewer subagent flipped it before commit. Worth re-running for every sprint deliverable.

4. **Backend Architect's "no awaits in dedupe hot path" directive made tests easy.** `SeqDedupe.accept()` being synchronous means the test asserting `inspect.iscoroutinefunction(SeqDedupe.accept) is False` becomes load-bearing — if anyone makes it async, the test fails at definition time. That's the right way to encode an architectural decision.

5. **`pq.read_table()` auto-injects partition columns; `pq.ParquetFile.schema_arrow` doesn't.** Surfaced during Day 8 schema test. The library helpfully reads `date=...` and `market=...` directory components as columns, but tests asserting on raw file schema need to bypass that.

6. **`AsyncContextManager` lives in `contextlib`, not `collections.abc`.** The `AbstractAsyncContextManager` is the runtime class. `typing.AsyncContextManager` is a deprecation-pending alias. Cost me one rerun of test collection on Day 3.

---

## What we deferred

| Item | Original day | Now scheduled |
|---|---|---|
| 18-month KXBTC live backfill | Day 9 | Sprint 2 (operator-driven, hours of API calls) |
| 1-hour live integration run | Day 10 | Operator-driven on demand; script ready |
| Recorder compaction (small-file mitigation) | Sprint 1 | Sprint 2 |
| Add `received_at_ms` (wall-clock) to AcceptedTick | Sprint 1 | Sprint 2 if backtest needs sub-30s tick timing |
| PEM zeroization (`ctypes.memset` after key load) | Sprint 1 backlog M1 | Sprint 2 |
| TLS cert pinning for Kalshi domains | Sprint 1 backlog H3 | Sprint 4 (before live trading) |
| Textual TUI (replaces text dashboard) | Build plan Phase 7 | Phase 7 |

Conscious cut: dashboard is text, not Textual. The build plan calls for Textual in Phase 7; the text dashboard is a stopgap that ships today without adding a deferred dep.

---

## Hard rules carried from playbook — status

| Rule | Status |
|---|---|
| No market orders | ✅ Code uses limit-only; `place_order` only takes `type="limit"` |
| Backtest-to-live within 3% | Sprint 2 (no strategy yet) |
| NSF and Kalshi-specific errors logged as data | ✅ `_scrub_sensitive` + structlog event log |
| Never deploy if testnet/prod flags inconsistent | ✅ `_enforce_demo_only` gate in smoke + integration scripts |
| Daily journal | ✅ 8 JOURNAL entries (one per sprint day) |
| Cross-verify resolutions vs Binance/Coinbase | Sprint 5 (no live trading yet) |

---

## What carries into Sprint 2

Sprint 2 = Strategy & Backtest per `docs/SPRINT_PLAN.docx` §5. The pieces Sprint 1 leaves behind for Sprint 2:

1. **`AcceptedTick` stream** flowing through `pool.output` — Sprint 2 strategies consume from here
2. **`HistoricalRouter`** + DuckDB backfill — Sprint 2 backtest reads from these tables
3. **`ParquetRecorder`** running in production — feeds the Type 2 backtest dataset that compounds over time
4. **`PoolMetrics`** — Sprint 2 backtest reconciliation compares these counts against backtest-projected counts
5. **`check_clock_drift`** — guards every Sprint 2 entry point (backtest replay, dry-run, live strategy)
6. **`Settings.__repr__` redaction + `KalshiAPIError._scrub_sensitive`** — every Sprint 2 logger and dashboard inherits these for free

---

## Open issues for Sprint 2 to address

1. **Live integration not yet run.** The acceptance bar (1h uptime, no dupes, jitter reaper culls ≥5, no respawn budget breach) requires running `scripts/live_pool_integration.py --duration 3600` on the user's demo creds. Run when ready; document the results in `docs/JOURNAL/`.
2. **Kalshi historical endpoint shape unverified.** `_parse_trade` tolerates two plausible shapes; first real call will tell us which (or neither). Plan B is one Edit of the field name fallbacks.
3. **Per-partition file count grows unbounded.** Sprint 2 should add a compaction step that periodically merges small Parquet parts into one.
4. **Sprint 1 backlog medium-priority items unactioned:** PEM zeroization, TLS pinning, M2 truncate further. Triage at Sprint 2 planning.
5. **No pool.py × recorder.py integration test.** Each tested independently; together they ride on the live integration script. If that produces a discrepancy, fold it into a synthetic test.

---

## Subagent leverage in Sprint 1

Two subagent invocations meaningfully changed what shipped:

- **Backend Architect (Day 1 pre-implementation):** reshaped the package from a monolithic `layers.py` into the flat-typed layout above. Called out the dedupe hot-path rule, TaskGroup over gather, dedicated recorder thread pool, dedupe key per-market, `websockets max_queue` watch. Followed all of it; saved a refactor.
- **Code Reviewer (Day 1 post-implementation):** caught the L1 "no observable mid passes" bug before merge. That's a runtime bug it would have taken a live demo failure to surface. Worth $0.

Pattern to keep: pre-implementation architect review for any new subsystem; post-implementation code review before commit on anything that holds state or runs in async loops.

---

## Sprint 2 plan (preview)

Per `docs/SPRINT_PLAN.docx` §5, Sprint 2 ships:

- **Type 1 BTC window-open strategy** with proper backtest harness
- **Kalshi fee model** (per-contract fees as function of fill price)
- **Parameter sweep + 3-fold time-series CV + overfitting guard**
- **Cohort analysis** (US/Asian hours, weekday/weekend)
- **Strategy notebook** at `docs/strategies/type1_btc_open.md`

Acceptance: a candidate config that survives a held-out month with statistical significance (binomial p<0.05) and OOS Sharpe degradation <20% from IS.

---

## Bottom line

Sprint 1 was the engineering crucible. The architecture from BUILD_PLAN §2 is now real code with 282 tests behind it. Phase 0 carry-overs are zero. The pool runs against demo Kalshi when the operator wants. Sprint 2 builds the strategy logic on top of this foundation.

The two subagent reviews paid for themselves three times over. The biggest unforeseen friction was Python language gotchas (`@dataclass(slots=True)` + `__init__`, `AsyncContextManager` location, `pq.read_table` partition-column injection), not Kalshi-specific issues. That suggests Sprint 2's friction will be domain-specific (fee modeling, win-rate-vs-entry-price math, sweep statistics).

Tag commit `sprint-1-complete` when the live integration acceptance run passes.
