# Sprint 5 — Pagination fix, v2 backfill, Type 1 broken on full-window, Type 2 design

**Dates:** 2026-06-16 → 2026-06-17 (Sprint 5 Days 1-2)
**Commits:** `73d021c`, `3c4333b`. Branch 46 ahead of `origin/main`. 881 tests passing.

This entry covers the first two days of Sprint 5: the pagination fix that closed Sprint 4 retro open item #3, the v2 re-backfill that the fix unlocked, the strategically important finding that **Type 1's Sprint 4 acceptance result was a data-quality artifact**, and the Type 2 strategy design that's the credible next swing.

---

## Day 1: pagination fix + verification (`73d021c`)

Sprint 4 retro open item #3: the `_fetch_live` / `_fetch_historical` paths in `phantom.kalshi.historical` did a single API call with `limit=1000` and ignored the `cursor` field. For high-volume KXBTC15M markets (4000-8000+ trades per 15-min window), this captured only the most recent ~21% of the window. Wide-regime mid-prices — the data probe-3 said the actionable signal lives in — were unrecorded.

Fix: new `_fetch_paginated` helper that drains pages while `cursor` is non-empty, caps at 20 pages (= 20,000 trades) to bound pathological responses, returns partial results on mid-stream errors so multi-hour backfills are robust. Both `_fetch_live` and `_fetch_historical` delegate to it.

Tests: 7 new cases covering multi-page draining with correct cursor threading, single-page short-circuit, missing-cursor termination, mid-stream HTTP-500 partial-return, page-cap-stops-runaway, empty-page-with-cursor termination, parallel test on `/historical/trades`.

Live verification on `KXBTC15M-26MAY150045-45` (the highest-trade market from the Sprint 4 dataset):

| | Pre-fix | Post-fix |
|---|---:|---:|
| Trades captured | 978 | **7,620** |
| Window coverage | last 3.2 min only | **100%** (open + 125ms → close) |

The fix is a strict superset of the prior code. T-prefix markets (~7 trades/market) hit cursor termination on page 1 — same single-call behavior as before. KXBTC15M is where the change bites.

---

## Day 1-2: v2 KXBTC15M re-backfill

Same date range as Sprint 4 (May 2 → May 15, 14 days) but against the paginated code. Two-phase validation-first sequencing:

**Phase A (2 days, May 14 → May 16):** Validation run. 180 markets enumerated, 1,217,010 trades inserted, ~3.5h wall-clock. **Spot check on top-volume market: 100% window coverage** (open + 0.3s → close - 0.7s). Pagination delivered as designed.

**Phase B (14 days, resume against Phase A's DB):** Extended run. 1,137 new markets enumerated (180 from Phase A were skipped via 1ms-wide resume chunks). 6,010,733 new trades inserted, ~23h wall-clock. Zero HTTP/2 reconnects, zero errors.

**Combined v2 dataset at `data/kxbtc15m_v2.duckdb`:**

| Metric | v1 (Sprint 4) | **v2 (Sprint 5)** | Improvement |
|---|---:|---:|---:|
| Trades | 1,226,998 | **7,227,743** | **5.89×** |
| Tickers | 1,314 | 1,314 | identical |
| Markets table rows | 1,317 | 1,317 | identical |
| Avg trades/ticker | 933.8 | **5,500.6** | **5.89×** |
| Median trades/ticker | 942.0 | **5,274** | **5.6×** |
| Min trades/ticker | 540 | 635 | — |
| Max trades/ticker | 978 (page cap) | **12,809** | — |
| Trade time range | May 2 → May 15 | May 2 → May 15 | identical |

Same time range, same markets, same resolutions — the only delta is the inside of each window. Direct apples-to-apples comparison set up.

---

## Day 2: Step 5 v2 sweep on v2 data — Type 1 broken on full-window data

This was the make-or-break moment. Re-ran the same sweep config that produced Sprint 4's strict acceptance result (`--grid default --min-trades 3 --worst-cohort-floor -5 --min-cohort-trades 3`) against the v2 dataset, no regime guard.

### Result (4 sweep variants tried)

All variants produced near-zero PnL. Best by-val config in any variant:

| Sample | v1 (page-cap data) | **v2 (full-window data)** |
|---|---|---|
| TRAIN trades | 11 | **3** |
| TRAIN win rate | 18.2% | 66.7% |
| TRAIN mean PnL | +7.85c | +16.92c |
| VAL trades | 5 | **1** |
| VAL mean PnL | +11.72c | **-43.71c** |
| TEST trades | 9 | **0** |
| TEST mean PnL | +35.11c | **0c (no entries)** |

### Mechanism — why v1 looked profitable

The v1 dataset captured trades only in the final ~3 min of each window. At that point, prices have collapsed to terminal levels (e.g., NO markets show yes_ask ≈ 5c, YES markets show yes_ask ≈ 95c).

Type 1's entry decision at WindowOpen interacts with these terminal prices via the FillSimulator. For a NO-resolved market where BTC is slightly above strike:

1. Strategy at WindowOpen: BTC > strike → direction = YES, place limit at view.yes_ask.
2. With v1 data: first observable yes_ask is ~5c (terminal). Strategy enters YES at 5c.
3. Resolution: NO → entry loses 5c (small).
4. The 2-of-11 train winners were NO-resolved markets where BTC briefly went above strike and got close to settling YES, then payout 100c each → +95c per win.

This is **not** a directional-edge strategy; it's a terminal-mispricing arb. The 18.2% win rate × 95c-per-win produced +35-41c mean PnL on test. Looked profitable; wasn't actually about the directional thesis.

### Mechanism — why v2 reveals the truth

With v2's full-window data:

1. Strategy at WindowOpen: same direction decision.
2. First observable yes_ask is now the mid-price at minute 0 (e.g., 40-50c).
3. Required win rate to break-even at entry=50, target=100 is ~50%. Confidence-from-margin at 0.1% margin is ~0.55. Just barely passes the breakeven gate.
4. Most windows skip on `confidence_below_required_wr` or `entry_above_cap`. Only 3 windows pass all gates on train. Those 3 are essentially coin-flips: 2 win, 1 lose. Val/test see even fewer entries, dominated by noise.

Bottom line: **Kalshi's KXBTC15M market efficiently prices in BTC's directional signal by minute 0.** Type 1's edge-via-BTC-vs-strike-at-WindowOpen doesn't exist on full-window data.

### What this means for Sprint 4 acceptance #2

The strict-pass result (`sprint-4-complete` tag context) is real for what it measured, but what it measured was data-conditioned by the page-cap. The pagination fix in Sprint 5 made the truth visible. **Sprint 4's "first profitable real-Kalshi Type 1" needs to be re-graded as: first sweep run that passed both gates against a data slice that didn't capture pre-resolution microstructure.**

This is exactly the discipline of running real-data sprints — find weaknesses before live capital is involved. Better to learn this in Sprint 5 than Sprint 6 (live).

---

## Day 2: Type 2 strategy design + commit (`3c4333b`)

The Sprint 4 retro listed "regime classifier v2" as open item #5. With v2 data + the Type 1-broken finding, this is now the critical path.

Hypothesis (from Sprint 4 probe-3):
- **Tight-regime** markets — `yes_mid` already pinned at extremes by minute N — have priced in the outcome. No edge for a directional bet. Skip them.
- **Wide-regime** markets — `yes_mid` still in a 30-70c band at minute N — haven't fully priced in BTC's drift over the first N minutes. A directional bet at minute N captures the remaining-window convergence.

### Design

`Type2BtcMidWindow` in `src/phantom/strategy/type2_btc_mid_window.py`:

- **No WindowOpen action.** Key contrast with Type 1.
- **One-shot entry at minute N.** On each Tick: if not yet attempted AND `view.now >= window_open_at + entry_after_seconds` (default 300s = minute 5), make the entry decision exactly once. `attempted_entry` flag prevents re-fires.
- **9 gates** (in order):
  1. Resolve strike (`view.strike_usd` first, then ticker-parse fallback)
  2. `forbidden_utc_hours` regime guard (same mechanism as Type 1's Step 6)
  3. External health
  4. Margin (`|ext - strike| / strike` ≥ `min_external_margin_pct`)
  5. **Regime gate (the new feature):** `yes_mid` must be in `[regime_min_yes_mid, regime_max_yes_mid]` (default 30-70). Outside band → `NoOp("regime_tight")`.
  6. Direction (YES if margin > 0, NO if margin < 0)
  7. Spread gate
  8. Hard entry-price cap
  9. Confidence-vs-required-win-rate (same map as Type 1)
- **Fill / exit logic identical to Type 1.** Single-leg target exit by default; ladder support inherited.

Construction validates the regime band (`0 ≤ min < max ≤ 100`), `entry_after_seconds ≥ 0`, and all the standard Type 1 invariants.

### Tests

25 new cases in `tests/test_strategy_type2.py`:
- Entry timing: window-open emits no action; ticks before cutoff suppressed; first eligible tick triggers entry; second tick after entry doesn't re-fire; failed entry still flips attempted flag; custom `entry_after_seconds` respected; zero seconds means first tick fires.
- Regime gate: low-mid skip, high-mid skip, in-band proceed, boundary inclusivity, construction validation.
- Direction logic: YES path, NO path, strike-via-view.
- Skip reasons: invalid_strike, external_unhealthy, no_mid_available, spread_too_wide, entry_above_cap.
- `forbidden_utc_hours`: hour-in-set skip, hour-not-in-set proceed, range validation.
- Exit handling: fill plans exit at target, WindowClose clears position.

Test count: 881 passing (was 855 entering Sprint 5). Ruff clean.

### Probe results on v2 data (`scripts/probe_type2.py`)

Walked Type 2 with defaults through all 1,218 windows from the v2 dataset. Diagnostic only — no fills, no exits, no PnL.

| Outcome | Count | % of windows |
|---|---:|---:|
| Skip: external_too_close_to_threshold | 1,135 | 93.2% |
| Skip: regime_tight | 52 | 4.3% |
| Skip: confidence_below_required_wr | 19 | 1.6% |
| Skip: entry_above_cap | 2 | 0.2% |
| **Entries fired** | **10** | **0.8%** |

Entry details:
- 7 YES entries: 3 wins / 7 = **42.9%** entry-tick win rate
- 3 NO entries: 3 wins / 3 = **100%** entry-tick win rate
- Combined: **6/10 = 60%** entry-tick win rate
- Entry prices: 31-48c (median 40)
- yes_mid at entry: 30-69 (median 46) — confirms wide-regime band working

**Implied unit economics** (rough, pre-fill, pre-exit, pre-fee):
- 7 YES @ median 40c, 3 wins: 3×60 − 4×40 = +20c gross
- 3 NO @ ~50c, 3 wins: 3×50 = +150c gross
- ~17c/trade gross average across 10 trades

### Caveats

- Sample size (10 entries) is tiny. The 60% combined win rate has very wide confidence interval. Need a full backtest sweep to get fills + exits + PnL with the actual harness behavior.
- 93.2% of windows skip on margin (0.1% threshold rarely met at minute 5). Loosening the margin or sweeping it could surface more entries but also bring in lower-confidence ones.
- The regime band (30-70c) is a guess from probe-3. Should be a sweep parameter.
- `entry_after_seconds=300` (minute 5) is also a guess. Earlier/later might be better.

These knobs are exactly what the Sprint 5 next commit (Type 2 sweep integration) will tune.

---

## Open items going into Sprint 5 Day 3+

1. **Wire Type 2 into the sweep pipeline.** Add a parallel `Type2SweepConfig` (or extend `SweepConfig` with a `strategy_kind` field) and a CLI flag on `scripts/sweep_type1.py` (or new `scripts/sweep_type2.py`). Run a full CV on the v2 dataset to get real backtest numbers. **THIS is the next commit.**
2. **Tune regime band + entry_after_seconds + min_margin as sweep parameters.** The defaults are guesses; the sweep grid should explore them.
3. **Re-evaluate Sprint 4 acceptance #2 in light of the Type 1-broken finding.** The `sprint-4-complete` tag annotation should get an addendum, or a new note in HANDOFF, acknowledging that the strict pass was data-conditioned. (Optional but recommended for honesty.)
4. **Cross-universe T-prefix vs KXBTC15M v2 notebook.** Still on the Sprint 4 retro open-items list. Lower priority now that Type 2 work is in flight.
5. **Live wide-regime capture** (Sprint 4 retro open item #4). Now partially obviated by the pagination fix — wide-regime data is in the v2 dataset. The live pool capture is still useful for going-forward data, but no longer a blocker for Step 6/strategy work.

---

## Sprint 5 burn-down (Days 1-2)

| Day | Planned | Shipped | Commit |
|---|---|---|---|
| 1 | Pagination fix (retro #3) | ✅ `_fetch_paginated` helper; 7 new tests; verified live (978→7,620 trades on top market) | `73d021c` |
| 1-2 | v2 re-backfill (Phase A + B) | ✅ 7.2M trades / 1,317 markets / 14 days, full window coverage | — |
| 2 | Step 5 v2 sweep | ⚠️ **finding:** Type 1 broken on full-window data; Sprint 4 result was page-cap artifact | — |
| 2 | Type 2 strategy + probe (retro #5) | ✅ `Type2BtcMidWindow` + 25 tests + probe script; 60% entry-tick win rate on 10 entries over 1,218 windows | `3c4333b` |
| 3+ | Type 2 sweep integration + full backtest | ⏸ next commit | — |

## Closing (Days 1-2)

Sprint 5 Days 1-2 substantially advanced the project's understanding of the universe. The pagination fix exposed a critical data-quality assumption that had inflated Sprint 4's headline result. The v2 backfill is the real-data foundation that Sprint 4 thought it had. Type 2 is the next credible swing — same regime-thesis-from-probe-3 turned into code, validated against the now-correct data.

The honest framing — that Type 1's Sprint 4 result was a page-cap artifact — is uncomfortable but right. The cohort gate did catch a real signal at 14:00 UTC in Sprint 4; what it didn't catch is that the OTHER 23 hours of Type 1 entries were also data-conditioned. With v2 data, Type 1 produces 0-3 entries and ~0c PnL. The strategy doesn't have an edge in this universe at this entry timing. Type 2 might.

---

# Day 3 (2026-06-18) — Type 2 sweep + train-cohort diagnostic: Type 2 doesn't have edge either

The pivot from probe to full sweep produced four iterative runs, then a definitive diagnostic. The headline finding is identical in shape to Day 2's Type 1 finding: **the val/test "positive" results were sample-size and selection artifacts**. Type 2's real performance on a statistically-meaningful sample is a 3.9% win rate at -2.70c/trade.

## What shipped

- **Sweep integration commit** (`425d93c`): `SweepConfig` made polymorphic via `strategy_kind: Literal["type1", "type2"]` with Type-2-only fields (`entry_after_seconds`, `regime_min_yes_mid`, `regime_max_yes_mid`). `make_strategy()` branches; CLI gains `--strategy {type1, type2}` plus Type-2-config flags. 4 new tests. 885 total.
- **--margins CLI override** (`836d9a3`): the grid's hard-coded margins (0.001, 0.005, 0.01) are tuned for 1-hour markets; KXBTC15M wants smaller. The new `--margins LIST` flag overrides the grid's margin dimension without touching the cross-product of other dimensions.
- **Train-cohort diagnostic** (`scripts/analyze_type2_train_cohorts.py`): loads v2 windows, applies the chronological 60/20/20 split, runs the loose-gate Type 2 winner config on the train slice ONLY, prints all 24 UTC-hour cohorts with their PnL and which fail the -5c floor.

## Iteration 1: Type 2 sweep with tight gates (default grid)

Same config as the Step 5 v4 Type 1 acceptance run, but `--strategy type2`. `--min-trades 1` (sparse signal expected) + cohort floor -5c.

| Sample | Trades | Win | Mean PnL | Sharpe |
|---|---:|---:|---:|---:|
| TRAIN | 4 | 75% | +37.65c | 1.71 |
| VAL | 1 | 0% | -34.55c | 0 |
| TEST | 2 | 50% | +56.08c | 99.86 |

OOS gate: ✅ PASS (-262.3% degradation = improvement). Cohort gate: ❌ FAIL — "no cohort with ≥3 trades; cannot evaluate floor". Sample too small to gate-evaluate.

The +56c test result on **2 trades** looked promising, but the sharpe of 99.86 is the artifact of zero variance across 2 similar trades.

## Iteration 2: loose gates (--margins 0.0001,0.0005,0.001, regime [20,80])

The tight gates were over-restrictive: probe showed 93.2% of windows skip on the 0.1% margin floor. Loosening to allow 0.01% margin + widening the regime band from [30,70] to [20,80] should surface more entries.

| Sample | Trades | Win | Mean PnL | Sharpe |
|---|---:|---:|---:|---:|
| TRAIN (ranked) | 8 | 50% | +16.49c | 0.96 |
| VAL (winner picked) | 57 | 8.8% | +4.97c | 0.84 |
| TEST | **54** | **13%** | **+12.00c** | **1.99** |

OOS gate: ✅ PASS (-141.4% = improvement). Cohort gate: ❌ FAIL at 18:00 UTC (9 trades, 0/9 wins, -22.82c).

This looked like the real deal — statistically meaningful trade count, sharpe ~2, positive test PnL. Same "cohort surfaces real bleed" pattern as Sprint 4 Step 5.

## Iteration 3: regime guard for 18:00 UTC

Applied `--forbidden-utc-hours 18`. Whack-a-mole: the cohort gate moved to the next-worst.

| Sample | Trades | Win | Mean PnL | Sharpe | Cohort fail |
|---|---:|---:|---:|---:|---|
| TEST | 51 | 13.7% | +12.98c | 2.09 | 07:00 UTC (6 trades, 0/6, -20.12c) |

Test metrics held up — slight improvement, in fact. The strategy's overall +12c edge appears robust to which one hour is excluded.

## The diagnostic: how many bad hours total?

If only 2-3 hours are bad, Sprint 4 Step 6's multi-hour guard is the disciplined fix. If many hours are bad, the strategy is regime-brittle and guarding them all is overfitting.

Ran `scripts/analyze_type2_train_cohorts.py` to enumerate ALL train-set cohorts on the loose-gate Type 2 winner config:

**Result: 11 of 24 UTC hours below the -5c floor on TRAIN.** Roughly half the day is unprofitable.

```
00:00 UTC   3 trades   0.0% win   -33.12c  FAIL
02:00 UTC   4 trades   0.0% win   -13.63c  FAIL
05:00 UTC   4 trades   0.0% win   -10.11c  FAIL
06:00 UTC   5 trades   0.0% win   -26.48c  FAIL
07:00 UTC   4 trades   0.0% win   -13.95c  FAIL
10:00 UTC   7 trades   0.0% win   -27.71c  FAIL
16:00 UTC   6 trades   0.0% win    -8.13c  FAIL
17:00 UTC   6 trades   0.0% win   -25.39c  FAIL
18:00 UTC   5 trades   0.0% win   -29.34c  FAIL
19:00 UTC   6 trades   0.0% win   -18.58c  FAIL
23:00 UTC   5 trades   0.0% win   -31.97c  FAIL
```

And critically — the TRAIN-set overall economics:

```
trades:    129
total PnL: -348.32c
mean PnL:  -2.70c/trade
win rate:  3.9%
```

## The chain of dilution — Type 2's real economics

| Step | Sample | Win % | Mean PnL/trade | Interpretation |
|---|---:|---:|---:|---|
| Probe (Day 2) | 10 entries | 60% | (+17c implied) | Sampling bias |
| Sweep tight (Day 3) | 7 total | 50% train, 50% test | +37c/+56c | Tiny-sample noise |
| Sweep loose (Day 3) | 119 total | 8.8% val / 13% test | +4.97c / +12c | Looked statistically real, but val-pick selected an outlier config |
| **Train diagnostic (Day 3)** | **129** | **3.9%** | **-2.70c** | **True picture** |

The probe's 60% entry-tick win rate was sampling bias. The sweep's test +12c was the val-picked config landing on a favorable subset. **Type 2 with 129 trades on train is a losing strategy.**

## Why the val/test picked positive configs

The chronological 60/20/20 split puts train at May 2-9, val at May 9-12, test at May 12-15. Each slice is a different market regime. The val-picked config is the one that worked in the val period; that period happened to be more favorable to the configuration than train.

Plus the "best by val" rule on a sparse-signal strategy creates a heavy selection bias — out of 72 configs, the val-best is statistically expected to be a positive outlier even if the true distribution is centered near zero.

## Strategic conclusion

**Both Type 1 and Type 2 fail when properly stress-tested against full-window KXBTC15M data.** The architectural pattern "directional bet on BTC vs strike at time T" doesn't have edge here. Kalshi's KXBTC15M market efficiently prices in BTC's signal at both minute 0 (Type 1) and minute 5 (Type 2).

The Sprint 4 retro listed open item #5 as "regime-aware strategy v2". Type 2 was that work product. It doesn't work. The next swing needs to be **fundamentally different from the BTC-vs-strike pattern**:

1. **Mean-reversion at price extremes.** When `yes_mid` is at 90+ with 10+ min to close, the convergence probability is high. Bet against extremes regardless of BTC direction.
2. **Order-flow imbalance (taker_side aggressiveness).** Probe-3 didn't analyze taker_side. The v2 data has it. Aggressive YES-side takers at low yes_mid could indicate undervaluation.
3. **Settlement-source-aware external signal.** Kalshi settles on CF Benchmarks BRTI, not Binance close. Binance has been our external proxy. Using actual BRTI (or constructing a better proxy from multiple sources) could sharpen the directional signal — IF the issue is "noise in external", which the train diagnostic suggests is not the bottleneck (the issue is the market efficiency).
4. **Arbitrage / no directional thesis.** Look for bid/ask gaps or temporary mispricings rather than betting on BTC direction.

## Sprint 5 burn-down (post-Day-3)

| Day | Status |
|---|---|
| 1 | ✅ Pagination fix (`73d021c`) |
| 1-2 | ✅ v2 backfill (Phase A + B, 7.2M trades) |
| 2 | ⚠️ Type 1 v2 finding: page-cap-data-conditioned |
| 2 | ✅ Type 2 strategy + 25 tests + probe (`3c4333b`); probe 60% win rate (sampling bias) |
| 2 | ✅ Sprint 5 Days 1-2 docs (`dd79648`) |
| 3 | ✅ Sweep integration (`425d93c`) |
| 3 | ✅ `--margins` CLI override (`836d9a3`) |
| 3 | ⚠️ Type 2 sweeps + train-cohort diagnostic: **Type 2 also doesn't have edge** |
| 4+ | ⏸ Strategic decision: which next-strategy direction? |

## Closing (Day 3)

Sprint 5 has now stress-tested both Type 1 and Type 2 against full-window KXBTC15M data. Neither has edge. The two-day arc from Day 2's Type 1 finding to Day 3's Type 2 finding is the disciplined sequence: build, test, find the leak, build the next thing, test it, find the next leak.

The **strategic implication for Sprint 5+** is that the BTC-vs-strike directional architecture is exhausted on this universe at this granularity. Different feature(s) are needed. The v2 dataset is rich enough to support whatever comes next; that's the foundation Day 1's pagination fix laid.

Sprint 5 has been brutally honest with itself. That's how it should be.
