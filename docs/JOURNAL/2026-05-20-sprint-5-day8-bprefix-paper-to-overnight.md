# Sprint 5 Day 8 — B-prefix alpha: from BUILD verdict to overnight-run prep

**Date:** 2026-05-20 (Sprint 5 Day 8)
**Commits:** Day 8 arc `aa93854` → `b4f32bb` (24 commits) + the overnight-prep `feat(live)` launcher commit. 1215 tests passing, ruff clean.

After three independent dead-strategy findings in Sprint 5 (Type 1, Type 2, passive arb — all killed on Day 6), the Day 6 pivot bet on **(b) a different universe + (c) asymmetric info**: KXBTC **B-prefix range bins** priced against a log-normal model fed by realized vol. Day 8 took that thesis from "banked data" all the way to "one-command overnight paper run." This entry covers the whole arc: operator validation → strategy-as-code → the live paper runner → two wall-clock runs (one of which caught a real-money loser) → the in-memory BRTI settlement → tonight's overnight-run prep.

---

## Operator validation → BUILD verdict (`fe1abbc`, `b328e56`)

The thesis: Kalshi B-prefix bins settle on the simple average of the final 60 s of CF Benchmarks BRTI. A log-normal/GBM range-bin model fed live spot + realized vol produces an implied probability per bin; the edge is `implied − market_mid`. The offline runner (`experiment_alpha_source.py`, Day 8 Task 2b) replays banked bins tick-by-tick; `analyze_alpha_source.py` scores the edge fee-adjusted with Wilson CIs.

On ~8,700 B-prefix bins / ~28,300 trades (May 18-20, the only window Kalshi's settled-markets API still served):

- **edge ≥ +2c → +5.3pp** realized over market.
- **edge ≤ −2c → −7.2pp** (i.e. the model correctly flags overpriced YES → SELL).
- Both net-positive after Kalshi fees once a stale-quote filter is applied.

**Verdict: BUILD a lightweight trading layer.** The signal is real and survives fees. Caveat recorded loudly: this is a 2-day window, not a walk-forward (see the data constraint below).

---

## The 10-30 min anomaly + refined guards (`bd0b6ab`)

Slicing the edge by time-to-close exposed a band where the model **overshoots**: in the 10-30 min window the BUY-YES edge looked huge but realized poorly. Root cause: BTC mean-reverts on ~15-20 min timescales, so a 20-min-out "cheap" bin often drifts back through the strike before close. The model assumes GBM (no mean reversion), so it over-credits those bins.

Fix encoded as gate guards: trade only the **5-10 min** `[300,600)` and **30-60 min** `[1800,3600]` bands, skip the 10-30 min dead zone, and clamp the implied-prob band to `[0.1, 0.5]` (the model is best-calibrated on longshot-to-coinflip bins, not near-certainties).

---

## Strategy-as-code (`f1ffd21`, `bea3a63`, `c9e5e88`, `bd111e3`)

- **`b_prefix_alpha.py`** — a pure `evaluate_gate(*, yes_bid_cents, yes_ask_cents, spot_usd, sigma_annualized, floor_usd, cap_usd, seconds_to_close, config) → GateDecision | GateSkip`. No I/O, fully unit-tested, every skip path named in `SKIP_REASONS`.
- **`sweep_b_prefix.py`** — replays the experiment CSV through the *actual* gate code path and reports trades / skip histogram / PnL by side. This is the bridge that proves the production gate reproduces the analysis numbers.
- **Sensitivity sweep finding:** `min_edge=10c` is dominant — it roughly **triples** cap-weighted PnL/$ (+0.06 → +0.21) vs the 5c default by dropping marginal trades. 10c is now the runner default.
- **`BPrefixAlphaStrategy`** — a Strategy-Protocol wrapper (`on_event`/`on_window_close`) so the same gate plugs into both the backtest harness and the live adapter. WindowOpen caches floor/cap/spot/sigma (sigma from `view.external.recent_prices`); Tick applies the gate; one-trade-per-window, held to settlement.
- **Loader populates `recent_prices`** so the E2E backtest of the strategy runs green — the live adapter already populates the same field, so backtest and live share one code path.

---

## Walk-forward data constraint (discovered the hard way, `0769b19`)

Tried to extend the backfill to 7 days for a walk-forward. **Kalshi's settled-markets enumeration only returns ~3 days of recent history** — run on May 20, the earliest retrievable close was May 17 23:00. Retroactive walk-forward beyond ~3 days is impossible. The implication is structural: walk-forward validation must **accumulate forward** (daily backfill cron, or continuous live capture), which is exactly why the multi-hour paper run below matters.

---

## The live paper runner + settlement sources (`cfc8a21`, `f97443e`, `c8d5737`, `db6e54c`)

`scripts/paper_trade_b_prefix.py` polls active B-prefix bins, runs each through `evaluate_gate`, and books **PAPER** fills (it never calls `place_order` — that path is intentionally unbuilt and gated). `PaperBook` owns the accounting (one-trade-per-bin, settlement PnL via the shared `KalshiFeeModel`). `analyze_paper_session.py` pairs entry/settle JSONL rows and compares realized PnL to the backtest's +0.21 cap-weighted reference.

Three settlement sources, each faithful-source-first with a proxy fallback at session end:
- **proxy** (default): Binance 1m close vs floor/cap — apples-to-apples with the backtest.
- **kalshi**: the finalized market `result` field.
- **brti**: the simple 60 s average of the live BRTI feed — *the exact value Kalshi settles on*.

When the user noted a B77550-type bin disagreement, this is what proved the proxy can diverge from true settlement near a bin boundary — motivating the BRTI path.

---

## Two wall-clock runs — one caught a real-money loser (`f1393f7`, `f9bbda0`, `8d30f8c`, `b4f32bb`)

Background-tracked tasks get reaped in this shell, so both runs were launched detached via `Start-Process` and polled via a bounded watcher.

**Run #1** (~50 min, proxy): 75 scans, 14,616 bin-evals, 4 entries, 1 settled (`B77875` BUY YES, lost −8.5c). Two outcomes:
1. The full live loop verified end-to-end: discovery → gate → paper entry → settlement → PnL → JSONL → analyzer.
2. **A wide-spread negative-EV bug, caught before any capital was risked.** Two entries (`B77550` bid 5 / ask 95; `B77750` bid 10 / ask 90) were booked SELL YES because `edge = implied − mid` saw a huge gap vs the meaningless ~50c mid — but the *executable* price was the 5-10c bid, making them ≈ −9c EV each by the model's own probability. The backtest never saw this: the `kalshi_db` loader synthesizes bid/ask at ±1c (2c spread), so 80-90c live spreads never appeared. **Fix (`f1393f7`): `GateConfig.max_spread_cents` (default 10)** rejects illiquid bins. The backtest sweep is byte-identical (zero `spread_too_wide` skips at 2c synthetic spreads). The wall-clock run earned its keep on the first try.

**Run #2** (~50 min, fixed gate, with `capture_brti.py` banking concurrently): 75 scans, 14,700 bin-evals, 5 entries, 1 settled (`B77550` SELL YES, **WON +62.4c**), `spread_too_wide` 28. Outcomes:
1. **Spread fix confirmed in production** — 28 illiquid traps rejected; the same `B77550` bin that was a bid-5/ask-95 trap far-from-spot in run #1 was, *near close*, a liquid bid-64/ask-72 legit +EV trade that won.
2. **BRTI 60 s-average settlement validated against REAL banked data.** capture_brti banked 2,978 ticks (~1 Hz) over the 22:00 close. The true 60 s-BRTI-average for `B77550` = **$77,442.58** (47 ticks in window) → resolves NO → **agrees with the proxy**. The settlement path is now validated on live data, not just synthetic tests.
3. **In-memory BRTI stream (`8d30f8c`).** A file-based `--settle-source brti` couldn't run concurrently with capture_brti (DuckDB single-writer lock). Reworked so the runner owns its own BRTI WS stream into a rolling in-process buffer (`_BrtiBuffer` + `_brti_consumer`), reading the 60 s window directly. Concurrent live true-settlement now just works — and a BRTI-settled run no longer needs capture_brti at all.

**Still open:** only 1 settled trade per run (need 30+ for a verdict). Both runs cut off before the *next* event's close. The 30+-settled validation is a genuine multi-hour operator run.

---

## Overnight-run prep (this session)

The remaining gap before the 30+-settled run was operational, not strategic — and one real reliability hole:

- **`scripts/launch_overnight_paper.ps1`** — a one-command detached launcher. Defaults to a **10 h** session with `--settle-source brti` (self-streaming, no DuckDB), `min_edge=10c`. Preflights `.env` + locates `uv`, launches `paper_trade_b_prefix.py` hidden+detached via `Start-Process` (survives the terminal closing), writes timestamped `jsonl`/`console.log`/`err.log` + a `.meta.json`, and prints the monitor / analyze / stop commands.
- **Runner hardening.** `_scan_once` called `list_active_markets` with no error handling — a single Kalshi 5xx at hour 2 would crash the whole overnight session. The 50-min runs never hit this wall. Now each scan/settle cycle is wrapped: a transient error is logged + counted (`cycle_errors`, surfaced in the summary) and retried next poll; clean-shutdown signals still propagate; the final settle pass is guarded so the end-of-run summary always prints.

Verified with a 7 s end-to-end smoke through the actual launcher: detached cleanly, scanned **196 live bins**, exited with a full summary, `cycle errors: 0`.

---

## Lessons

1. **The wall-clock run is non-negotiable for network-bound strategy code.** The backtest's 2c synthetic spread hid an entire class of negative-EV trade (`edge = implied − mid` is meaningless when the book is 5/95). One 50-min paper run surfaced it. Same lesson as the Day 6 Coinbase loader: MockTransport tests are necessary but not sufficient.
2. **Settlement fidelity matters at the boundary.** Proxy (Binance 1m close) and true settlement (BRTI 60 s average) usually agree but *can* diverge near a strike. Validating the BRTI path against real banked ticks — not just synthetic fixtures — is what makes `--settle-source brti` trustworthy for the verdict run.
3. **Unattended ≠ attended.** Code that survives a 50-min babysat run can still crash an overnight one. Hardening the poll loop and proving the *exact* launch command end-to-end (not just the happy path in a REPL) is part of "prep," not an afterthought.
4. **`--live` stays gated.** No order-placement path is built. It waits until a 30+-settled paper session shows PnL tracking the backtest's +0.21.
