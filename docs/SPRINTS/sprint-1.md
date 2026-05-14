# Sprint 1 — Data Layer

**Started:** 2026-05-14 (Day 1)
**Length:** 10 working days
**Goal:** Ship a production-grade 6-layer hardened WebSocket pool with parallel Parquet tick recorder, hardened for Kalshi. Historical-routing logic that switches between live and cutoff endpoints transparently.

---

## Architecture (locked after Backend Architect review)

Package shape — `src/phantom/kalshi/pool/`:

```
pool/
├── __init__.py        # public: Pool, PoolConfig, AcceptedTick, RejectionReason
├── config.py          # PoolConfig dataclass (N, jitter window, hard caps, clock, conn_factory)
├── frame.py           # Frame, AcceptedTick, RejectionReason
├── conn.py            # ManagedConnection: wraps KalshiWS + per-conn state (L4 flag, EMA)
├── filters.py         # L1 quality_gate, L3 stale_guard, L4 first_tick_skip — pure functions
├── dedupe.py          # SeqDedupe — bounded OrderedDict, FIFO eviction
├── reaper.py          # L2 dynamic spawn + L6 anti-jitter controller
├── metrics.py         # EMA, accept counters, structured logging hooks
├── startup.py         # L5 staggered_startup helper
├── pool.py            # Orchestrator: owns connections, runs reaper loop, emits AcceptedTick
└── recorder.py        # ParquetRecorder — separate asyncio.Task subscribing to Pool output
```

Layer model:
- **Per-frame filters (L3, L4):** plain `(frame, conn_state) -> Frame | RejectionReason` functions.
- **Pool-level controllers (L2, L6):** methods on `Reaper`, fired by Pool's 4s control loop.
- **L1 warmup:** `async Pool.warmup(markets) -> bool` runs before trading window.
- **L5 staggered startup:** helper in `startup.py`, `asyncio.sleep(i * stagger_ms / N)`.

Testability:
- `PoolConfig.clock: Callable[[], float] = time.monotonic` — tests inject fake clock.
- `PoolConfig.connection_factory: Callable[..., AsyncContextManager]` — tests inject FakeWS.
- `tests/fixtures/ws_streams.py` — deterministic synthetic frame generators.

---

## Backlog (10 stories + carry-overs)

### Pool layers (from BUILD_PLAN §5 Phase 1)
| ID | Story | Est | Day | Status |
|---|---|---|---|---|
| S1-1 | L1 Warmup & Quality Gate | 0.5d | 1-2 | in progress |
| S1-2 | L2 Dynamic Spawning + dedupe | 1.5d | 3-4 | pending |
| S1-3 | L3 Stale Tick Guard | 0.5d | 5 | pending |
| S1-4 | L4 First-Tick Skip | 0.25d | 1 | in progress |
| S1-5 | L5 Staggered Startup | 0.25d | 1 | in progress |
| S1-6 | L6 Anti-Jitter Reaper | 1d | 6-7 | pending |
| S1-7 | Parquet tick recorder | 1d | 8 | pending |
| S1-8 | Historical routing | 0.5d | 9 | pending |
| S1-9 | KXBTC 18-month backfill | 1d | 9 | pending |
| S1-10 | Pool dashboard CLI | 0.5d | 10 | pending |

### Carry-overs from Phase 0 backlog (SPRINT1_BACKLOG.md)
| ID | Item | Day | Status |
|---|---|---|---|
| C-1 | structlog JSON logging | 2 | pending |
| C-2 | NTP-sync check at startup | 5 | pending |
| C-3 | httpx pool limits explicit | 2 | pending |
| C-4 | `__repr__` redaction on Settings | 2 | pending |
| C-5 | Truncate KALSHI-ACCESS-* from error bodies | 2 | pending |
| C-6 | Wire-format fixture test | 5 | pending |
| C-7 | Path with percent-encoded chars test | 5 | pending |
| C-8 | `.gitignore` extras (p8, pfx, ed25519, etc.) | 1 | pending |
| C-9 | `.env.example` placeholder cleanup | 1 | pending |
| C-10 | Explicit `verify=True` on httpx/websockets | 1 | pending |
| C-11 | Dynamic ticker discovery (replaces SMOKE_TICKER env) | 9 | pending |

### Deferred to Sprint 2+
- PEM zeroization (M1 from Sec review) — Sprint 2
- TLS cert pinning (H3 from Sec review) — Sprint 4 (before live)
- key_id truncation pattern broader — Sprint 2

---

## Day-by-day schedule

**Day 1 (today):** Package skeleton + L4 + L5 + L1 + mock WS fixtures + tests for those three. Polish carry-overs C-8, C-9, C-10.
**Day 2:** Finish L1 if not complete; structlog wiring (C-1); httpx limits (C-3); `__repr__` redaction (C-4); error-body truncation (C-5).
**Days 3-4:** L2 Dynamic Spawning + dedupe + ManagedConnection lifecycle + Reaper skeleton.
**Day 5:** L3 Stale Tick Guard + NTP-sync check (C-2) + wire-format fixture test (C-6) + percent-encoded path test (C-7).
**Days 6-7:** L6 Anti-Jitter Reaper + per-conn EMA + budget enforcement.
**Day 8:** Parquet recorder + thread-pool isolation.
**Day 9:** Historical routing + KXBTC backfill + dynamic ticker discovery (C-11).
**Day 10:** Pool dashboard CLI + 1-hour live integration test on demo + verification + retro.

---

## Acceptance criteria

1. **Each of the 6 layers has at least one unit test** that fails if the layer is disabled.
2. **1-hour live run on demo WS**: zero crashes, zero duplicate accepted ticks, jitter reaper culls ≥5 connections, respawn budget (max 20/min) never exceeded.
3. **Parquet files for the run are readable** via pyarrow and row count matches the live counter.
4. **Backfill produces a DuckDB table with ≥1M rows** of historical BTC trade data.
5. **Historical routing test**: request straddling the 3-month cutoff returns merged data with no duplicates and no gaps.

---

## Definition of Done (per story)

- Code merged to main with at least one passing test exercising the new behavior.
- Config via `.env` / `PoolConfig` — no hardcoded values.
- Structured logging via structlog (after C-1 lands), no `print()` in pool code.
- Risk-relevant paths exercised in dedicated negative tests.
- Journal entry mentions surprises and decisions.

---

## Hard rules carried from Phase 0 (non-negotiable)

- No market orders. Limit-only with spread tolerance.
- Backtest-to-live within 3% gate stands.
- NSF and Kalshi-specific errors logged as data, not noise.
- Never deploy if testnet/prod flags are inconsistent.
- Daily journal entry under `docs/JOURNAL/`.

---

## Risk register (Sprint 1 specific)

| Risk | Mitigation |
|---|---|
| Kalshi rate-limits N=100 connections from one IP | Start N=20, ramp to 100 incrementally; document IP-per-connection plan if needed |
| WS auth expires mid-session | Detect 401 frames, reconnect with fresh signature, preserve dedupe set |
| Tick recorder I/O blocks event loop | Buffer in memory, flush via dedicated thread pool, never await on disk |
| Historical endpoint schema differs from live | Normalize both into one Trade dataclass; unit-test both paths |
| `asyncio.gather` cancels everyone on one failure | Use `asyncio.TaskGroup` with per-task exception isolation |
| Kalshi `seq` not monotonic across markets | Dedupe key includes ticker: `(market_ticker, seq)` |

---

## Day 1 deliverable (this session)

**Package skeleton + L4 + L5 + L1 + mock fixtures + tests + carry-overs C-8/C-9/C-10.**

That's:
- New files in `src/phantom/kalshi/pool/`: `__init__.py`, `config.py`, `frame.py`, `conn.py`, `filters.py`, `startup.py`
- New files in `tests/`: `fixtures/__init__.py`, `fixtures/ws_streams.py`, `test_pool_filters.py`, `test_pool_startup.py`, `test_pool_warmup.py`
- Updates to `.gitignore` and `.env.example`
- Code Reviewer subagent audit before commit
- Journal entry + commit + push
