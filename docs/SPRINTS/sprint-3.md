# Sprint 3 — Hybrid Backtest & Strategy Hardening

**Started:** 2026-05-31 (Day 1, planned)
**Length:** 10 working days
**Goal:** Replace synthetic BTC random walks with **real Binance/Coinbase BTC price history** while keeping Sprint 2's synthetic Kalshi orderbook generator. Add the cohort-stability gate the Day 9 finding exposed. Replace single-exit with staggered ladders. Re-run the sweep on hybrid data and refresh the strategy notebook.

## Pivot from the original plan (2026-05-14 decision)

The original Sprint 3 plan called for `BacktestWindow.from_duckdb` reading Sprint 1's `backfill_kxbtc.py` output. Pre-flight discovered that `backfill_kxbtc.py` only enumerates `status="open"` markets — currently-active, future-dated hourly KXBTC events with no historical trade data. The script structurally cannot produce historical Kalshi data without a redesign (which would require either a `status=settled` enumeration the codebase doesn't yet have, or live-pool accumulation over weeks).

**Decision:** Sprint 3 ships against a **hybrid dataset** — real BTC prices from Binance/Coinbase public historical APIs + Sprint 2's synthesized Kalshi orderbook from BTC-vs-threshold mapping. This tests the strategy against real BTC microstructure and regime shifts without blocking on a Kalshi backfill redesign.

**Deferred to Sprint 4 or later:** real Kalshi orderbook data (bid/ask, trade tape). Either via redesigned backfill (enumerate settled markets) or live-pool accumulation. Sprint 4's reconciliation step will tell us whether the synthesized book differs materially from the real one.

---

## What Sprint 2 left behind for Sprint 3

From `docs/RETROS/sprint-2.md` open issues:

1. **Strategy is regime-fragile on synthetic data.** Day 9 cohort analysis showed Day 8 winner loses money in 12 of 24 hour cohorts. Real-data cohort analysis is the first thing to run once data loads.
2. **No real-data sweep run yet.** Day 8 result is synthetic only. Sprint 3 must produce a real-data winner before any dry-run.
3. **`run_full_pipeline` doesn't gate on cohort stability.** Missing guard, not a stretch goal.
4. **Single exit, not staggered ladders.** Playbook's `$0.40 → $0.60/$0.65/$0.70` is deferred from Sprint 2.
5. **Sweep is single-threaded.** Real-data run may benefit from `multiprocessing`; conditional on first-run timing.

The live-pool ↔ strategy adapter explicitly moves to **Sprint 4 dry-run prep**, not Sprint 3 — Sprint 3 stays focused on getting backtest right on real data.

---

## Architecture

```
src/phantom/backtest/
├── loaders/                          # NEW (Sprint 3)
│   ├── __init__.py                   # public API
│   ├── binance_historical.py         # Day 1-2: REST /api/v3/klines puller + DuckDB cache
│   └── hybrid.py                     # Day 3: real BTC prices + synth Kalshi book → BacktestWindow
├── cohorts.py                        # Sprint 2; Day 4 adds worst_cohort_floor gate
├── harness.py                        # Sprint 2; Day 6-7 extends for multi-leg exits
└── sweep.py                          # Sprint 2; Day 4 extends pipeline to return CohortReport

src/phantom/strategy/
├── type1_btc_open.py                 # Day 6-7: emits staggered EnterLimit(action="sell")
└── exits.py                          # NEW Day 6-7: ExitLadder spec + helpers

scripts/
├── backfill_binance.py               # NEW Day 1-2: pull klines into local DuckDB cache
├── sweep_type1.py                    # Sprint 2; Day 8 adds --hybrid flag
└── cohort_type1.py                   # Sprint 2; Day 9 reads from hybrid sweep
```

### Carried decision from Sprint 2

**Backtest = live by construction.** The Day 1-2 loaders return `BacktestWindow` (same shape Sprint 2 ships); the harness and strategy don't change. The contract test continues to forbid `asyncio` / `time` / `kalshi.*` imports inside `strategy/` and `signals/` — loaders live under `backtest/loaders/`, which can use anything it needs.

---

## Story backlog (10 stories)

| ID | Story | Est | Day | Status |
|---|---|---|---|---|
| S3-1 | Binance historical-kline REST client + DuckDB local cache | 1.5d | 1-2 | pending |
| S3-2 | Hybrid window generator: real BTC prices + synth Kalshi book → BacktestWindow | 1d | 3 | pending |
| S3-3 | `worst_cohort_floor` gate on `run_full_pipeline` | 1d | 4 | pending |
| S3-4 | Mid-sprint check: 8-scenario suite green on hybrid windows | 0.5d | 5 | pending |
| S3-5 | `ExitLadder` spec + Type 1 emits 3-leg staggered sells | 1d | 6 | pending |
| S3-6 | Harness handles partial fills + multi-leg exit accounting | 1d | 7 | pending |
| S3-7 | First hybrid sweep against the wide grid (~6 months real BTC) | 1d | 8 | pending |
| S3-8 | Hybrid cohort analysis + (optional) confidence-model refit | 1d | 9 | pending |
| S3-9 | Strategy notebook refresh + Sprint 3 retro | 0.5d | 10 | pending |
| S3-10 | Tag `sprint-3-complete` | 0.25d | 10 | pending |

---

## Day-by-day schedule

**Day 1-2:** Binance historical-kline puller. `BinanceHistoricalClient` wrapping `GET /api/v3/klines` (public, no auth, generous rate limits). `KlineRecord` dataclass. Local cache to `data/binance.duckdb` (separate from `data/backfill.duckdb` which stays empty for now). Cache schema: `klines(symbol TEXT, interval TEXT, open_ms BIGINT, open_cents BIGINT, high_cents BIGINT, low_cents BIGINT, close_cents BIGINT, volume DOUBLE, PRIMARY KEY (symbol, interval, open_ms))`. Plus `klines_progress(symbol, interval, last_fetched_ms, fetched_at)` for resume. `scripts/backfill_binance.py` driver. Tests against fake REST + in-memory DuckDB. Pull a real 6-month BTCUSDT 1m sample (~260K rows) end-to-end to confirm.

**Day 3:** `hybrid.py` window generator. Takes a `BinanceHistoricalSource` (reads from cache) plus a `HybridConfig` (threshold spacing, window seconds, ticks per window, base spread). For each window in the time range: read the real BTC path from the cache, pick a threshold near the open price (matching Sprint 2's synthetic logic), synthesize Kalshi book ticks from BTC-vs-threshold mapping (reuse the tanh-clipped mid logic from `synthetic.py`), set `external_at_open` to the real BTC open price, resolve based on real close vs threshold. Output `tuple[BacktestWindow, ...]` identical in shape to synthetic. Tests cover threshold-spacing variants and resolution correctness on hand-crafted price paths.

**Day 4:** `worst_cohort_floor` gate on `run_full_pipeline`. New parameter, default `None` (off, preserves Sprint 2 behavior). When set, the pipeline runs the val winner against the **full window set** (not just val), buckets by hour-of-day via Sprint 2's `split_by_hour_of_day`, and rejects if the worst hour-cohort mean PnL falls below the floor. `SweepReport` grows a `cohort_report: CohortReport | None` field. Backward compatible — Sprint 2 tests stay green.

**Day 5:** Mid-sprint check. Generate a hybrid BacktestWindow set covering ~30 days of real BTC. Run `scripts/dry_strategy.py` adapted to consume hybrid windows (probably just `--hybrid --days 30`). Some windows should produce entries; some should hit the same skip codes as on synthetic. If hybrid runs produce zero trades across the 8 canonical scenarios, gate parameters need tuning before Day 8.

**Day 6:** Staggered exits — strategy side. Define `ExitLadder` as a frozen dataclass: `legs: tuple[ExitLeg, ...]` where each `ExitLeg(fraction: float, price_cents: int)`. Type 1 emits multiple `EnterLimit(action="sell", count=fraction*total, price_cents=...)` on entry fill. Strategy gains a `exit_ladder: ExitLadder | None` parameter; `None` falls back to Sprint 2's single-exit-at-`target_exit_cents` behavior. 8-scenario suite extended with 2-3 new scenarios where the BTC path crosses each leg cleanly.

**Day 7:** Staggered exits — harness side. `FillSimulator` already handles per-order limits; verify multi-leg accounting. `_replay_one_window` aggregates partial fills into a single `TradeRecord` (one trade per window) or multiple records (one per filled leg). Decision pending Day 6 implementation; default: one record per leg, easier cohort-analysis math. Acceptance test: same data with all legs at the same price = same PnL as single-exit (sanity check #4 from acceptance criteria).

**Day 8:** First hybrid sweep. `scripts/sweep_type1.py --hybrid --start 2025-11-01 --end 2026-04-30 --grid wide`. Runs 1280 configs against ~6 months of real BTC + synth book. Reports winner; OOS guard + worst_cohort_floor gate both must pass.

**Day 9:** Hybrid cohort analysis. `scripts/cohort_type1.py --hybrid` runs the Day 8 winner against the full time series. Hour-of-day / session / weekday-weekend breakdowns. If real-BTC data shows the same regime fragility as synthetic, add a time-of-day skip filter to `Type1BtcWindowOpen`. Optional: refit confidence model (linear → sigmoid) if hybrid PnL distribution suggests a different curve.

**[Day 9 skipped 2026-06-07]** Day 8's cohort gate already verified the headline finding — the worst UTC-hour cohort on real BTC is **+25.66c** (14:00 UTC, 95 trades, 85.3% win), and every cohort is positive. The Sprint 2 Day 9 regime fragility does not reproduce on real BTC. Building a separate hybrid cohort analysis script would have produced essentially the same gate-passes report against the same data. Time-of-day skip filter and confidence-model refit both move to Sprint 4 (after real-Kalshi reconciliation, which is the real calibration step). The cohort gate stays as the deployment-readiness check in `run_full_pipeline`.

**Day 10:** Strategy notebook refresh — replace synthetic results with hybrid results, document the production config. Sprint 3 retro. Tag `sprint-3-complete`.

---

## Acceptance criteria

1. **Hybrid backtest harness replays a 30-day window set in under 5 minutes.** (Sprint 2 acceptance #1 was pure synthetic; this is the real-BTC version.)
2. **Chosen config has positive PnL on a held-out month of real BTC data with binomial p<0.05.** (Sprint 2 acceptance #3 carry-over.)
3. **`worst_cohort_floor` gate has rejected at least one candidate during the sweep — proving it works.** (New, derived from Day 9 finding.)
4. **Staggered exit ladders backtest within 3% of single-exit on identical data with all legs at the same price.** Sanity check on the multi-leg accounting.
5. **8-scenario regression suite still 8/8 green** (Sprint 2 Day 5 invariant; doesn't regress through Sprint 3's strategy changes).
6. **Sprint 2's pure-synthetic tests still pass unchanged.** The hybrid path is additive; Sprint 2's `generate_synthetic_windows` and all of `test_backtest_synthetic.py` stay green.

---

## Hard rules carried from Sprints 1+2

- No market orders. Limit-only with spread tolerance.
- Strategy code forbidden from `asyncio`, `time`, `kalshi.*` imports — contract test enforces.
- No global state. Strategy IS the state machine.
- Every skip has a reason.
- Entry price math is a gate, not advice.
- Backtest must match live within 3% (Sprint 4 validates).
- Daily journal entry under `docs/JOURNAL/`.
- No commits without user permission.

### Hard rules new for Sprint 3

- **Cohort-stability is a deployment gate, not a preference.** A config that passes OOS-degradation but fails `worst_cohort_floor` is not shippable. The Day 9 finding made this non-negotiable.
- **Real-data is not the only source.** Synthetic-data tests stay green throughout — they're the regression suite for the loaders. Real-data is the validation layer.
- **Loaders are tested against in-memory DuckDB / fake REST,** not against the production `data/backfill.duckdb` file. Tests must remain deterministic.

---

## Risks

| Risk | Mitigation |
|---|---|
| Binance API rate-limits or gaps | Pull in 1000-bar chunks, respect Retry-After, cache locally so reruns don't re-fetch. 6 months × 1m bars ≈ 260K rows ≈ 260 chunks — generous under Binance's 1200-weight/min limit. |
| Synthesized Kalshi book mis-represents real microstructure | Documented Sprint 4 reconciliation task. Sprint 3 is honest that hybrid backtest is not the live behavior; it's directional validation against real BTC moves. |
| Hybrid sweep finds zero profitable configs | Document honestly, refit confidence model, consider mean-reversion variants. Don't fall in love with synthetic-data findings. |
| Staggered exits introduce subtle PnL bugs | Acceptance criterion #4: same data with all legs at the same price must produce same PnL as single-exit. |
| Binance is the only source — fragility | Coinbase fallback is documented future work; Sprint 3 ships Binance-only. Sprint 4 adds Coinbase consensus if Binance reliability becomes an issue. |

---

## Open architectural decisions (locked at Day 1 plan-update)

1. **Market-resolution truth source.** Hybrid windows derive resolution from real Binance close vs threshold (option a from the original plan). Sprint 4 reconciliation will validate against real Kalshi resolutions when the proper Kalshi backfill exists.

2. **Bid/ask proxy.** Sprint 2's synth book logic (tanh-clipped mid from BTC-vs-threshold, configurable spread). Real Kalshi bid/ask is Sprint 4+.

3. **TickPoint density.** Same as Sprint 2 synthetic: configurable `ticks_per_window` (default 10), evenly spaced. The hybrid generator pulls 1m Binance bars and resamples to the configured tick density.

4. **Multi-leg exit accounting.** First pass: one `TradeRecord` per leg filled. Per-cohort math stays additive; Sprint 4 may revisit if SweepResult-level reporting gets noisy.

---

## What carries into Sprint 4

Sprint 4 is **dry-run on demo with real account credentials**. Sprint 3 leaves Sprint 4:

1. Hybrid-validated `Type1BtcWindowOpen` config (subject to passing hybrid sweep + cohort gate).
2. Binance historical loader, repointed at recent dates for live-mirror data.
3. ExitLadder spec stable enough to drive live orders.
4. Cohort-stability gate as the deployment-readiness check.

Sprint 4 then ships:
1. **Redesigned Kalshi backfill** — enumerate settled markets (`status=settled` or `/historical/markets`), pull real Kalshi trades. Replaces the structurally-broken `backfill_kxbtc.py`.
2. **Parquet loader** for live recorder data (proper bid/ask).
3. **`pool.py` ↔ strategy event-stream adapter** (`AcceptedTick` → `Tick`).
4. **Risk validator** wired up (was pass-through in Sprint 2).
5. **Backtest-to-live reconciliation:** same week of data, hybrid vs real Kalshi, document divergence.
6. **Live integration acceptance run for Sprint 1** (still operator-driven; closes `sprint-1-complete`).

---

## External inspiration sources (study before Sprint 4-5 strategy work, do NOT copy)

### [aulekator/Polymarket-BTC-15-Minute-Trading-Bot](https://github.com/aulekator/Polymarket-BTC-15-Minute-Trading-Bot)

Polymarket-targeted but the **strategy/signal layer is portable in concept**. Reviewed 2026-05-31; explicit decision: not used in Sprint 3, flagged as Sprint 4-5 inspiration only. Do not copy code (different stack, different market, different testing rigor).

**Architectural disagreements** (carry forward as phantom-copy's deliberate divergence, not gaps):
- Built on NautilusTrader 1.222.0 + ~95 deps (Redis, Prometheus, Grafana, web3, py_clob_client). Phantom-copy keeps the Python-only async stack per BUILD_PLAN §2.
- 65KB monolithic `bot.py` vs phantom-copy's modular strategy/signals/backtest packages.
- 30% SL / 20% TP exit model vs phantom-copy's "hold to win at resolution + staggered scale-out" (Sprint 3 Day 6-7).
- Claims "~75% win rate in early simulation" without described OOS guard or cohort discipline; phantom-copy keeps the Sprint 2 sweep + OOS + cohort gate.

**Worth studying for Sprint 4-5 strategy variants** (read for ideas; rebuild under phantom-copy discipline if adopted):
- `core/strategy_brain/signal_processors/spike_detector.py` (8.2KB) — price/volume spike detection. Candidate as a SKIP filter (avoid trading during spikes) or as a Type-2 entry trigger.
- `core/strategy_brain/signal_processors/tick_velocity_processor.py` (8.4KB) — measures tick speed. Could complement Type 1's directional bet — fast moves toward threshold = stronger signal.
- `core/strategy_brain/signal_processors/orderbook_processor.py` (8.7KB) — L2 depth + imbalance. Aligns with BUILD_PLAN §2's "order-book imbalance + external price reference" L2 signal layer that hasn't been built yet.
- `core/strategy_brain/signal_processors/deribit_pcr_processor.py` (11KB) — Deribit put/call ratio. Novel external signal — phantom-copy doesn't use options data anywhere today.
- `core/strategy_brain/fusion_engine/signal_fusion.py` (7.2KB) — weighted-voting across multiple signals. Multi-signal architecture pattern.
- `feedback/learning_engine.py` (10.4KB) — adaptive signal-weight optimization. Online-learning approach for the fusion weights.

**Explicit do-not-adopt list:**
- NautilusTrader as a runtime. Use only the *idea* of an actor-style strategy if it fits; rebuild on our event-driven `on_event` interface.
- Redis for state. Strategy IS the state machine; no externalization.
- Polymarket CLOB / web3 / Polygon. Different market, different auth.
- Solana RPC. Irrelevant to Kalshi.
- Grafana + Prometheus. Phantom-copy plans Textual TUI in BUILD_PLAN §7.

**Where this lands on the roadmap:**
- Sprint 4: orderbook_processor concepts may inform the live-pool L2 extension (if we add L2 data capture beyond Sprint 1's L1).
- Sprint 5+: a `Type2BtcMultiSignal` strategy class as a second-strategy variant. Would compose spike + tick velocity + orderbook imbalance + Type 1's external-price gate via a phantom-copy-native fusion (NOT NautilusTrader). Lives under `src/phantom/strategy/type2_*.py`, same contract test forbidding asyncio/kalshi.* imports.
