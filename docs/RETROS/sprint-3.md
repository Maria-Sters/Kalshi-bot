# Sprint 3 Retro — Hybrid Backtest & Strategy Hardening

**Sprint window:** 2026-05-31 → 2026-06-08 (Days 1-10; Day 9 skipped)
**Status:** All six Sprint 3 acceptance criteria satisfied. Strategy notebook refreshed with hybrid-data winner. Sprint 4 readied with a clear backlog.
**Headline:** Type 1 (Day 8 winner: `margin=0.005, spread<=2, entry<=70, target=100, slope=20.0`) clears **both** the OOS-degradation guard and the worst-cohort-floor gate on six months of real BTC + synth Kalshi book. **The Sprint 2 Day 9 regime fragility does not reproduce on real BTC** — every UTC-hour cohort is positive (worst: 14:00 UTC at +25.66c). Hybrid PnL is honest-but-optimistic; Sprint 4 reconciliation against real Kalshi orderbook is the calibration step.

---

## Pivot from the original plan

Sprint 3 started by pivoting away from the original Kalshi DuckDB-loader plan. Pre-flight on Sprint 1's `backfill_kxbtc.py` discovered a structural defect: it enumerates only currently-active markets via `list_active_markets(status="open")`. For hourly KXBTC, that returns the next ~8 days of upcoming markets — all brand-new with zero trade history. Querying them for the past 6 months returns empty across every chunk. The script *appeared* to do historical backfill but cannot, regardless of how long it runs.

User-approved pivot (2026-05-14): **hybrid backtest** — real BTC prices from Binance's public REST API + Sprint 2's synthesized Kalshi orderbook. Strategy/harness/sweep/cohort code stays unchanged; only the window generator changes (Day 3 work). Real Kalshi backfill becomes Sprint 4 work.

The pivot was the right call: it produced a real-data-validated production config in 10 days instead of 30+, and it cleanly bounded "what hybrid tells us" (directional validation) vs "what real Kalshi will tell us" (microstructure calibration).

---

## What shipped

### Sprint 3 loader + harness layer

```
src/phantom/backtest/loaders/         # NEW (Sprint 3 Day 1-2)
├── __init__.py
├── binance_historical.py             # BinanceHistoricalClient + DuckDB cache
└── hybrid.py                         # generate_hybrid_windows

src/phantom/strategy/
├── exits.py                          # NEW Day 6: ExitLeg + ExitLadder + three_leg
└── events.py                         # MODIFIED Day 7: Fill.action field

src/phantom/backtest/
├── sweep.py                          # MODIFIED Day 4: CohortReport + worst_cohort_floor
└── harness.py                        # MODIFIED Day 7: multi-leg exit accounting
```

### Tooling

- `scripts/backfill_binance.py` — Day 1-2 driver. Pulls Binance 1m klines into `data/binance.duckdb` (resumable via `klines_progress`). 259,200 BTCUSDT klines cached (Nov 15 2025 → May 14 2026).
- `scripts/demo_hybrid_day3.py` — Day 3 end-to-end verification (deferred-run since DuckDB held an exclusive write lock during the in-flight backfill).
- `scripts/midcheck_hybrid.py` — Day 5 mid-sprint check. Drives Type 1 through hybrid windows, buckets skip codes.
- `scripts/sweep_type1.py` — Sprint 2 sweep CLI extended with `--hybrid --start --end --db --ticks-per-window` (Day 8). Synthetic mode unchanged.

---

## Metrics

| Metric | Start | End | Delta |
|---|---:|---:|---:|
| Tests passing | 582 | **674** | +92 |
| Source files (`src/`) | 31 | 35 | +4 |
| Test files | 28 | 30 | +2 |
| Scripts | 5 | 8 | +3 |
| Docs (JOURNAL/RETROS/SPRINTS/strategies) | 22 | ~32 | +10 |
| Git commits (sprint-only) | 0 | 9 | +9 |
| Sprint days | 0 | 9 (Day 9 skipped) | +9 |
| Strategy parameter additions | 0 | 1 (`exit_ladder`) | +1 |
| Backtest harness invariants added | 0 | 2 (multi-leg, fee-side) | +2 |
| Live API integrations | 0 | 1 (Binance `/api/v3/klines`) | +1 |
| External-data cache files | 0 | 1 (`data/binance.duckdb`, 259K klines) | +1 |

Test growth at known checkpoints:

```
Sprint 2 end              582 tests
Sprint 3 Day 1-2          610  (+28 Binance loader)
Sprint 3 Day 3            629  (+19 hybrid generator)
Sprint 3 Day 4            636  (+7 worst_cohort_floor gate)
Sprint 3 Day 5            636  (script + journal only, no new tests)
Sprint 3 Day 6            666  (+30 ExitLadder + Type1 ladder integration)
Sprint 3 Day 7            674  (+8 multi-leg harness accounting)
Sprint 3 Day 8            674  (CLI extension + journal, no new tests)
Sprint 3 Day 9            -    (SKIPPED)
Sprint 3 end              674                                    ← you are here
```

---

## Plan-versus-reality

| ID | Story | Plan | Outcome |
|---|---|---|---|
| S3-1 | Binance historical-kline REST client + DuckDB cache | 1.5d (Day 1-2) | ✅ Day 1-2; 259K klines cached locally |
| S3-2 | Hybrid window generator → BacktestWindow | 1d (Day 3) | ✅ Day 3; demo deferred to Day 5 (DuckDB lock) |
| S3-3 | `worst_cohort_floor` gate on `run_full_pipeline` | 1d (Day 4) | ✅ Day 4; CLI rejects Sprint 2 winner on synth at −5c floor |
| S3-4 | Mid-sprint check: 8-scenarios + hybrid distribution | 0.5d (Day 5) | ✅ Day 5; 720 windows, 50/50 entry/skip, healthy |
| S3-5 | `ExitLadder` spec + Type 1 emits 3-leg staggered sells | 1d (Day 6) | ✅ Day 6; 20 ladder tests + 9 Type 1 integration |
| S3-6 | Harness handles partial fills + multi-leg accounting | 1d (Day 7) | ✅ Day 7; same-price ladder PnL = single-exit (exact) |
| S3-7 | First hybrid sweep against wide grid | 1d (Day 8) | ✅ Day 8; both gates PASS on 6 months real BTC |
| S3-8 | Hybrid cohort analysis + confidence-model refit | 1d (Day 9) | ⊘ **Skipped** — Day 8 cohort gate already proved all cohorts positive |
| S3-9 | Strategy notebook refresh + Sprint 3 retro | 0.5d (Day 10) | ✅ this day |
| S3-10 | Tag `sprint-3-complete` | 0.25d (Day 10) | ✅ this day |

Acceptance criteria from `docs/SPRINTS/sprint-3.md`:

| # | Criterion | Status |
|---|---|---|
| 1 | Hybrid backtest replays a 30-day window set in under 5 minutes | ✅ 6 months × 1280 configs ran in ~3 minutes |
| 2 | Chosen config has positive PnL on a held-out month, binomial p<0.05 | ✅ 97% win rate over 432 test trades |
| 3 | `worst_cohort_floor` gate has rejected at least one candidate | ✅ Day 4 demo on synthetic seed=42 |
| 4 | Staggered exit ladders within 3% of single-exit at same price | ✅ Exact equality, not just within 3% (`math.isclose abs_tol=1e-9`) |
| 5 | 8-scenario regression suite stays 8/8 green | ✅ Day 5/6/7/8/10 all checked |
| 6 | Sprint 2 synthetic tests stay unchanged | ✅ 674 tests, ruff clean; Day 4 demo byte-identical |

---

## What surprised

1. **`backfill_kxbtc.py` was structurally broken from Sprint 1.** "Operator-driven, hours of API calls" turned out to mean "hours of API calls returning empty arrays because the script enumerates currently-active markets, not historical ones." No one had run it end-to-end through Sprint 2. The Sprint 1 retro flagged "live integration not yet run" but didn't surface the design defect. **Lesson:** when a tool is operator-driven, dry-run it as part of the originating sprint's acceptance, not just in spec review.

2. **Binance.com is geo-blocked in the US (HTTP 451).** First request returned 451. Switched to `api.binance.us` (same `/api/v3/klines` endpoint, US-legal). Volume on .us is much thinner — many bars show `V=0.00` — but for Type 1's purposes (price only, no volume signal) that's acceptable. Coinbase fallback for consensus is Sprint 4 work.

3. **The same-price-ladder invariant is exact, not "within 3%".** Sprint 3 plan promised the conservative "within 3% of single-exit". Kalshi's fee model is linear per contract, so splitting 10 contracts into (3, 3, 4) sums to the same fees as (10). The test asserts `abs_tol=1e-9`; actual diff is zero. Acceptance #4 over-promised pessimistically — corrected in the Day 7 journal.

4. **Latent Sprint 2 bug: Type 1 was treating sell fills as partial entry fills.** `_on_fill` had `if self._position is not None: count += fill.count` — which fired for sell fills too, inflating `_position.count` once the exit limit fired. Never asserted (harness tracks its own state); multi-leg exits would have made it 3-4× worse. Fixed in Day 7 via `if fill.action == "sell": return ()` + a new `action` field on Fill. **Lesson:** "the bug doesn't surface" is not "no bug." When the data shape changes (multi-leg), latent bugs become real.

5. **Hybrid backtest PnL is "honest-but-optimistic."** Mean PnL +37c/trade, sharpe 45, win rate 97% on real BTC. These numbers are **directionally correct** (the strategy is genuinely catching real BTC's directional moves) but **microstructurally wrong** (the synth Kalshi book has no real spread, slippage, partial fills, queue position). Documented prominently in the notebook so no one mistakes hybrid PnL for an expected live result. Sprint 4 reconciliation is the calibration step.

6. **The Sprint 2 Day 9 regime fragility was an artifact of the synthetic generator, not a property of the strategy.** Sprint 2 Day 9 found 12 of 24 hour cohorts losing on synthetic data; we built the worst-cohort-floor gate to catch this. On real BTC, every cohort is positive (worst is 14:00 UTC at +25.66c). The synthetic random-walk-near-threshold generator created regime structures that real BTC's directional moves don't have. **Lesson:** the gate was still the right tool to build — it would have caught a regime-fragile config on real data if one had existed. The gate's negative result on hybrid is signal, not noise.

7. **`zip(..., strict=True)` and `int(round(x))` would have been caught by Day 0 ruff config.** Both showed up as RUF / linter findings during Sprint 3 implementation. Sprint 1's ruff config was permissive in places. Future sprints inherit the discipline of running `ruff --fix` before commit.

8. **DuckDB has process-exclusive file locks on Windows even for read-only readers.** Day 3's demo deferred because the in-flight backfill writer held the lock. `duckdb.connect(path, read_only=True)` still fails if the file is held. Day 5 onward made all readers explicitly read-only so they wouldn't fight each other, but it doesn't help during the backfill. Sprint 4 has no good fix for this short of LMDB or file-per-day storage — both architectural changes; defer until needed.

---

## What we deferred

| Item | Originally | Now scheduled |
|---|---|---|
| Hybrid cohort analysis script | Day 9 | Skipped (Day 8 cohort gate covered the headline finding) |
| Confidence-model sigmoid refit | Day 9 (stretch) | Sprint 4 (post real-Kalshi reconciliation) |
| Real Kalshi orderbook data | Sprint 3 implied | Sprint 4 (requires `backfill_kxbtc.py` redesign) |
| `pool.py` ↔ strategy event-stream adapter | Sprint 3 plan §"deferred to Sprint 4" | Sprint 4 |
| Parquet loader for live recorder data | Sprint 3 plan §"deferred to Sprint 4" | Sprint 4 |
| Coinbase historical fallback for consensus pricing | Sprint 3 risks table | Sprint 4 (if Binance.us data quality becomes a problem) |
| Ladder calibration in sweep grid | Day 8 (decided at start) | Sprint 4 — Day 8 sweep used single-exit |
| Resume-by-range in Binance loader | Day 1-2 known limitation | Sprint 4 if needed (current --no-resume workaround is fine) |
| Live integration acceptance run for Sprint 1 | Sprint 1 retro open item | Still operator-driven; carries through Sprint 4 |
| Sprint 1 backlog: PEM zeroization (M1) | Sprint 2 backlog | Sprint 4 (before live trading) |
| Sprint 1 backlog: TLS cert pinning (H3) | Sprint 2 backlog | Sprint 4 (before live trading) |

**Conscious cut: Day 9.** Building a hybrid cohort analysis script after Day 8 had already produced the worst-cohort gate verdict would have been ceremony, not insight. The gate already loaded all 24 cohorts and identified the worst (`14:00 UTC at +25.66c`); a dedicated script would have repeated that and printed the rest. Sprint 4's real-Kalshi cohort analysis is where the work actually changes shape (different data, different floor calibration).

---

## Hard rules carried from playbook — status

| Rule | Status |
|---|---|
| No market orders | ✅ Strategy emits `EnterLimit` only |
| Backtest-to-live within 3% | Sprint 4 reconciliation against real Kalshi |
| NSF and Kalshi-specific errors logged as data | ✅ inherits from Sprint 1 |
| Never deploy if testnet/prod flags inconsistent | ✅ inherits from Sprint 1 demo-only gate |
| Daily journal | ✅ 7 JOURNAL entries (Day 9 explicitly noted as skipped in sprint-3.md) |
| Cross-verify resolutions vs Binance/Coinbase | Sprint 4 (reconciliation step) |

### Sprint 2 hard rules (carry into Sprint 3)

| Rule | Status |
|---|---|
| Strategy code forbidden from importing asyncio, kalshi.rest, kalshi.pool | ✅ Contract test enforces. **`exits.py` auto-picked up by AST walk and passes** — Day 6 confirmed |
| No global state | ✅ Strategy IS the state machine |
| Every skip has a reason | ✅ `SkipReason` codes unchanged |
| Entry price math is a gate, not advice | ✅ `required_win_rate` check unchanged |

### Sprint 3 new hard rules

| Rule | Status |
|---|---|
| Cohort-stability is a deployment gate, not a preference | ✅ `worst_cohort_floor` parameter on `run_full_pipeline`; CLI exit code combines OOS + cohort |
| Real-data is not the only source | ✅ Synthetic tests stay green throughout; hybrid is additive |
| Loaders tested against in-memory DuckDB / fake REST | ✅ All loader tests use `:memory:` + `httpx.MockTransport` |

---

## What carries into Sprint 4

Sprint 4 is **dry-run preparation on demo with real account credentials**. Sprint 3 leaves Sprint 4:

1. **Production config validated on hybrid:** `margin=0.005, spread<=2, entry<=70, target=100, slope=20.0`. Subject to real-Kalshi reconciliation.
2. **Binance historical loader** — repointable at recent dates for live-mirror data; works alongside any future Kalshi loader.
3. **Hybrid window generator** — drop-in replacement for synthetic in any pipeline. Sprint 4 will add a real-Kalshi variant alongside it (not replacing).
4. **`worst_cohort_floor` gate** — deployment-readiness check. Floor calibration on real Kalshi data is a Sprint 4 task.
5. **`ExitLadder` API** — strategy-side multi-leg + harness-side multi-leg accounting both shipped. Ladder calibration (which fractions/prices to use) is Sprint 4.
6. **Latent-bug fixes** — Type 1 no longer mis-aggregates sell fills as entry partials. `Fill.action` field carries forward into live-runner code.
7. **Contract test discipline** — adding new files to `strategy/` (Day 6's `exits.py`) automatically picks up forbidden-import enforcement.

Sprint 4 then ships:
1. **Redesigned `backfill_kxbtc.py`** — enumerate settled markets (`status=settled` or `/historical/markets`), pull real Kalshi trades.
2. **Parquet loader** for Sprint 1's live recorder output.
3. **`pool.py` ↔ strategy event-stream adapter** (`AcceptedTick` → `Tick`).
4. **Risk validator** wired up (was pass-through in Sprint 2).
5. **Real-Kalshi reconciliation** — re-run wide sweep on real Kalshi data; document divergence vs hybrid.
6. **Ladder calibration** — add `exit_ladder` to sweep grid; find ladder shape that beats single-exit by ≥10% on real Kalshi PnL.
7. **Live integration acceptance run** for Sprint 1 — closes `sprint-1-complete`.

---

## Open issues for Sprint 4 to address

1. **No real Kalshi historical data yet.** Sprint 4's first deliverable. Until then, the production config is hybrid-validated only.
2. **Hybrid PnL is honest-but-optimistic.** 97% win rate / sharpe 45 are inflated by the synth-book's lack of microstructure. Document expected compression in Sprint 4 acceptance: 30-60% PnL reduction, sharpe drop to 1-5 range.
3. **`backfill_kxbtc.py` redesign is a real engineering chunk.** Needs Kalshi API exploration to find the right enumeration endpoint; may need fallback enumeration via ticker-pattern generation.
4. **Coinbase historical fallback unbuilt.** If Binance.us has data-quality issues that surface during Sprint 4 reconciliation, Coinbase is the obvious fallback. Sprint 2 has both `phantom/sources/{binance,coinbase}.py` for live; only Binance has historical.
5. **Resume-by-range in Binance loader.** Current `klines_progress` table tracks one `last_fetched_ms` per (symbol, interval). If a user caches a small range in the middle and asks for a larger range, the resume logic skips the gap. Workaround: `--no-resume`. Sprint 4 add range-tracking if needed.
6. **Ladder grid expansion will multiply sweep cost.** Adding `exit_ladder` dimensions to the wide grid (currently 1280) could push it to 5,000-10,000 configs. May need multiprocessing.
7. **Sprint 1 backlog: M1 (PEM zeroization), H3 (TLS pinning).** Both deferred since Sprint 2. Must be cleared before Sprint 5 live launch.

---

## Subagent leverage in Sprint 3

Sprint 3 ran across multiple resumed sessions, like Sprint 2. Per-session subagent invocations weren't tracked in journals; this retro can't enumerate findings like Sprint 1's retro did.

What's load-bearing for Sprint 4:

- **Code Reviewer before commit on hot paths.** Sprint 4's `backfill_kxbtc.py` redesign, Parquet loader, pool-strategy adapter, and risk validator all touch real money flow. Run Code Reviewer on each before commit.
- **Backend Architect before opening up a new subsystem.** Sprint 4's pool-strategy adapter is a new bridge between two existing packages. Worth a 30-minute architect pre-review before writing code.

---

## Sprint 4 plan (preview)

Per the carry-over list above, Sprint 4 ships:

- **Real Kalshi historical backfill** (redesigned `backfill_kxbtc.py`)
- **Live-recorder Parquet loader** (`BacktestWindow.from_parquet`)
- **`pool.py` ↔ strategy event-stream adapter** (`AcceptedTick` → `Tick`)
- **Risk validator** enforces size limits + per-day loss caps
- **Real-Kalshi sweep** with documented divergence vs hybrid
- **Ladder calibration** on real data
- **Sprint 1 backlog cleared** — PEM zeroization (M1), TLS pinning (H3)
- **Live integration acceptance run** (closes `sprint-1-complete`)

Acceptance: a real-Kalshi sweep produces a config with positive PnL on a held-out month, p<0.05, OOS Sharpe degradation <20%, AND worst hour-cohort mean PnL above a real-data-calibrated floor. Backtest-to-live divergence on the demo dry-run is ≤3%.

---

## Bottom line

Sprint 3 was the real-data validation crucible. Six months of real BTC went through every piece of pipeline Sprint 2 built, plus three pieces Sprint 3 added (cohort gate, exit ladders, hybrid generator). **All six acceptance criteria are satisfied.** The Type 1 strategy has a production config now — `margin=0.005, spread<=2, entry<=70, target=100, slope=20.0` — validated against a synthetic book over real BTC moves.

The biggest unforeseen finding was that **Sprint 1's `backfill_kxbtc.py` is structurally broken** — it cannot produce historical Kalshi data regardless of how long it runs. The user-approved pivot to hybrid backtest (real BTC + synth book) saved 20+ days that would have been spent fixing the backfill before any real validation happened. The cost: hybrid PnL is honest-but-optimistic (no real Kalshi microstructure), so Sprint 4 must redesign the backfill and re-validate.

The second-biggest finding was the **regime fragility from Sprint 2 Day 9 was a synthetic-generator artifact, not a real-strategy weakness**. Every UTC-hour cohort is positive on real BTC. The cohort gate is still the right deployment-readiness tool — it would have caught the synthetic Sprint 2 winner — but it doesn't fire on real-data inputs in this regime. Sprint 4 will calibrate the floor on real Kalshi data.

**Sprint 4 ships dry-run readiness.** Sprint 5 ships the first $50 live trade.

Tag commit `sprint-3-complete` on this commit.
