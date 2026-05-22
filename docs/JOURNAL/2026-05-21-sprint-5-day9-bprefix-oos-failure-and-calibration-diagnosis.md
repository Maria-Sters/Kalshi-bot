# Sprint 5 Day 9 — B-prefix alpha fails out-of-sample; calibration diagnosis

**Date:** 2026-05-21 (Sprint 5 Day 9)
**Commits:** `fac4378` (overnight launcher + loop hardening) → `8770108` (live guard) → `c068649` (gate knobs) → `8cb037c` (--disable-short-band) → `0ab6d8a`/`4c4fe86` (A/B comparator) → this commit (diagnose_decay + docs). 1258 tests, ruff clean.

Day 8 ended on a "BUILD" verdict: the B-prefix log-normal-vs-mid gate showed +0.21 cap-weighted on the May 18-20 backtest. Day 9 built the full live infrastructure (hard-disarmed), ran it forward as an out-of-sample paper A/B, and the verdict **inverted**: live cap-weighted went negative. This entry is the story of that inversion and — more importantly — the diagnosis of *why*, because a negative result with a clear mechanism is the useful kind.

The headline up front: **no capital was ever risked.** The entire live path was built to be unarmable without a human-written verdict artifact, that artifact was never written, and the data never gave a reason to write it.

---

## The infrastructure (all PAPER, all disarmed)

Before any live data, the safety scaffolding:

- **`LiveExecutionGuard` (`8770108`)** — the single module that *could* send a real order, built as four ordered gates: (0) explicit `--live` arm, (1) a persisted human-written `paper_validation_passed.json` verdict, (2) live exchange-state breakers (balance floor, daily-loss cap; fails closed), (3) the structural `RiskValidator` on the concrete `EnterLimit`. Composes the existing RiskValidator rather than re-hand-rolling limits. 16 tests, the key one being "every non-happy path returns None without calling place_order."
- **Overnight launcher (`fac4378`)** + a poll-loop resilience guard so a transient Kalshi 5xx couldn't crash a 10h unattended run (it logs + counts `cycle_errors` and continues).
- Twice during this arc a pasted `LiveExecutionGuard` / comparator skeleton arrived built on fictional APIs (`get_available_balance`, `market_id`, sync `place_order`, auto-writing the verdict token). Each time the move was the same: do **not** run it, explain the real interfaces, and keep the human-in-the-loop arming gate intact. The third paste tried to *automate* writing the verdict token — exactly the step we made human-only — and was declined on principle (and was buggy: it paired on `market_id`, which our logs key as `ticker`).

---

## The gate-knob sweep: two live hunches, split by the backtest (`c068649`)

The first 50-min wall-clock reads suggested two refinements. Encoded both as opt-in `GateConfig` knobs and replayed the historical CSV through the real gate:

| variant (min_edge=10) | n | win% | cap-weighted |
|---|---:|---:|---:|
| baseline | 128 | 52.3% | +0.209 (reproduces) |
| +max-edge≥20 cap | 125 | 48.8% | +0.093 (WORSE) |
| +drop short band | 61 | 54.1% | +0.276 (BETTER) |
| +both | 58 | 50.0% | +0.100 |

The two hunches **split**: dropping the 5-10 min band helped the backtest (+32%); the max-edge cap *hurt* it (the ≥20c-edge cohort were backtest winners; capping a bin's high-edge first tick just defers entry to a worse later one). So only `--disable-short-band` was wired into the runner (`8cb037c`, default off) for a live A/B; the max-edge cap was shelved.

---

## The OOS A/B and its inversion (`0ab6d8a`, `4c4fe86`)

Two concurrent detached paper sessions (identical market conditions), settling on the true 60s-BRTI average via the in-process stream:

- **Control (dual-band):** 59 settled, 40.7% win, cap-weighted **−0.044**, −$1.07.
- **Treatment (30-60 min only):** 9 settled, 33.3% win, cap-weighted **−0.31**, −$1.30.

Watching control as the sample grew was the whole story: **+0.42 (n=11) → +0.14 (29) → +0.084 (34) → +0.039 (45) → −0.044 (59)**. A monotonic decay through zero — the early "edge" was small-sample variance in a favorable window, reverting to (and past) zero as n cleared 50. The read-only comparator (`compare_ab_session.py`, which imports `analyze_paper_session`'s proven pairing and deliberately does *not* import `write_verdict`) printed "KEEP DISARMED" at every check.

---

## The diagnosis: the market is efficient (`diagnose_decay.py`)

The breakdown localized the bleeding (YES side 13% win; ≥20c-edge −0.40; 5-10 min band −0.24), which *looked* like model overconfidence. The calibration test said otherwise:

- **Aggregate calibration is essentially perfect:** mean model implied P(YES) **0.223** vs realized settle-YES **0.220**. The log-normal is not overconfident; σ is not too low. That entire class of fix is ruled out.
- **The edge is the dead part.** Split by the side the model took: on YES bets it implied 0.256 but only 0.133 settled YES; on NO bets it implied 0.188 but 0.310 settled YES. **In both directions, when the model disagreed with the market, the market mid was the better estimator.** The NO side was directionally right 69% of the time and *still* lost money — buying NO at ~80c to win 20c is negative-EV at that hit rate once fees are in.
- **σ regime** was a minor red herring: live σ 0.273 vs backtest 0.323 (calmer live), but calibration held regardless.

So the mechanism is clean: **the public log-normal-vs-mid signal is fully arbitraged on B-prefix bins.** The market already prices them at least as well as the model. The +0.21 backtest was the model's deviations happening to be right over one 2-day window. This is why tuning can't save it — you can't tune your way to an edge over a signal the market has already priced in.

This is the **4th exhausted thesis of Sprint 5** (Type 1, Type 2, passive arb, and now B-prefix alpha), and the first one where we have a precise, calibrated reason for the failure rather than just "the numbers don't work."

---

## Lessons

1. **A 2-day backtest is a hypothesis, not a verdict.** +0.21 over 128 trades in one window inverted to −0.04 over 59 OOS trades. The monotonic decay as n grew is the tell — if the "edge" shrinks every time you add data, it isn't an edge.
2. **Calibration vs edge are different failures, and the fix differs.** A miscalibrated model you tune (σ, drift). A *well-calibrated model with a dead edge* you abandon — the market already knows what your model knows. The calibration check is what distinguishes them, and it should be the first diagnostic on any model-vs-market strategy.
3. **Paper-first + a human-gated arming token earned their keep.** The disciplined path turned "a backtest said +0.21" into "we know it's −0.04 live and why" at a cost of $0. The guard never had to say no, because the data never gave it a yes.
4. **Decline pasted code that automates a safety gate.** Three times a "cleaner" implementation arrived that either used fictional APIs or auto-wrote the arming token. The committed versions are correct, tested, and keep the human in the loop. Convenience that removes a human safety decision is not convenience.
