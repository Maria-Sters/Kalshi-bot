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

## Closing

Sprint 5 Days 1-2 substantially advanced the project's understanding of the universe. The pagination fix exposed a critical data-quality assumption that had inflated Sprint 4's headline result. The v2 backfill is the real-data foundation that Sprint 4 thought it had. Type 2 is the next credible swing — same regime-thesis-from-probe-3 turned into code, validated against the now-correct data.

The honest framing — that Type 1's Sprint 4 result was a page-cap artifact — is uncomfortable but right. The cohort gate did catch a real signal at 14:00 UTC in Sprint 4; what it didn't catch is that the OTHER 23 hours of Type 1 entries were also data-conditioned. With v2 data, Type 1 produces 0-3 entries and ~0c PnL. The strategy doesn't have an edge in this universe at this entry timing. Type 2 might.
