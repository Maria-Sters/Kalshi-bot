# Sprint 5 Day 6 — Step A debug arc + Step B integration

**Date:** 2026-05-18 (Sprint 5 Day 6)
**Commits:** `30c9c38`, `3fd47ae`, `47c15b0`, `54a2fa7` + 4 docs/HANDOFF commits. Branch 62 ahead of `origin/main`. 953 tests passing, ruff clean.

This entry covers a single dense session: the Coinbase loader runtime fix, the Step A pool frame-loss root-cause hunt (and one-line fix), the Step B consensus-external integration (loader + sweep CLI), and the 6h pilot launch.

---

## Coinbase loader: three runtime defects, all from the first real backfill (`30c9c38`)

The Step B foundation (`1be47e4`, Day 5) shipped with `httpx.MockTransport`-based tests that all passed. The first run against the actual Coinbase REST exposed three independent defects:

1. **Real data gaps terminate the loop.** Direct probe confirmed 2026-05-08 01:17 — 07:47 UTC has zero candles on Coinbase's BTC-USD 1m series. The original `fetch_range` loop had `if not page: break`, which silently truncated the cache at the first gap. Fix: skip empty chunks, advance cursor by the chunk window, continue.

2. **Resume boundary returns a duplicate.** `fetch_range_to_cache` bumped `start_ms` by `+1ms` on resume, then `fetch_page` rounded down to integer seconds for the Coinbase API and returned the boundary candle that was already cached. The "defensive stale page" check then exited immediately. Fix: bump by full `granularity_ms` on resume so the API doesn't return the duplicate.

3. **The defensive stale check was too aggressive.** It was meant to prevent infinite loops on a non-advancing API but treated "got duplicate boundary candle" the same as "stuck forever". Fix: unified empty/stale handling under a single `consecutive_no_progress` counter that advances cursor by `chunk_window_ms` and bails at `MAX_CONSECUTIVE_EMPTY_CHUNKS` (=10) consecutive no-progress chunks.

**Before fix:** 8,717 candles / 6 days / loop terminated at 2026-05-08 01:16.
**After fix:** 18,318 candles / 13 days / 97.8% coverage. Remainder is genuine Coinbase data gaps, not loader misses.

**Lesson recorded in the commit message:** tests with `MockTransport` are necessary but not sufficient for network-bound code paths. A 1-day smoke against the live API would have caught all three defects pre-merge. Worth adding to the checklist for future loaders.

---

## Step A debug arc: from "0 ticks" to "169 fps" via three probes (`3fd47ae`)

The Step A multi-market launcher (`2d1144f`, Day 5) shipped with `FakeWS` tests that all passed. The first prod pilot produced **zero accepted ticks across 8 minutes** despite 88 successful WS connections. v1.1 (`5a39729`) tuned the reaper to stop the visible connection churn — still zero data.

The debug arc used three probes to triangulate, each at a finer level of the stack:

### Probe 1: bypass `KalshiWS` directly

Wrote `.scratch_ws_probe.py` — a single `KalshiWS` instance subscribed to `orderbook_delta` for an active KXBTC15M market, draining `ws.messages()` for 60 seconds. Result: **11,748 frames in 60s** (~196 fps). Subscription ACK + orderbook snapshot + continuous deltas. Auth, channel, schema-version all confirmed correct.

### Probe 2: `ManagedConnection` directly (skip the pool's drain/classify)

The pool wraps `KalshiWS` in `ManagedConnection`. If the wrapper has a bug, the probe should produce fewer frames. Wrote `.scratch_conn_probe.py` — instantiate `ManagedConnection` exactly as the pool does (factory closure, output queue), start the task, drain the queue manually for 30 seconds. Result: **4,448 frames in 30s** (~148 fps). Wrapper is fine. The frames reach `pool.raw_frames` correctly.

### Probe 3: read the classifier

With frames reaching `raw_frames` but `pool.metrics.accepted` stuck at 0, the only remaining suspect was `pool._classify`. Inspection: L2 dedupe requires `(market_ticker, sequence)` and silently returns `None` when either is `None` — no counter, no log line. `Frame.market_ticker` returned the right value, but `Frame.sequence` looked at `payload["msg"]["seq"]`. The probe-captured prod payload showed:

```
{
  "type": "orderbook_delta",
  "sid": 1,
  "seq": 2,             <- HERE (top level)
  "msg": {"market_ticker": "...", "price_dollars": "0.4400", ...}
}
```

**Every orderbook_delta after the snapshot was silently dropped because the parser found `None`.** L4's first_tick_skip caught the snapshot (rejection logged), but everything subsequent vanished.

### Fix + verification

`Frame.sequence` now checks `payload.get("seq")` first (prod schema) with `payload["msg"]["seq"]` fallback (Sprint 1 fixtures / demo schema). Backward compatible with all existing tests. Four new unit tests cover both schema locations + the precedence rule.

90s post-fix smoke:

| Heartbeat | t | accepted | live_conns |
|---|---:|---:|---:|
| 1 | 0 | 0 | 0 |
| 2 | 30 | 4,846 | 1 |
| 3 | 60 | 10,121 | 1 |

4 Parquet partitions, 0.52 MB written to `data/orderbook/date=2026-05-18/market=KXBTC15M-26MAY181315-15/`. The launcher is production-ready.

### Why Sprint 1's demo acceptance didn't catch this

Sprint 1's acceptance run was 1 hour against the demo Kalshi endpoint. The demo apparently uses (or used) the schema where `seq` is nested in `msg` — same as the Sprint 1 fixtures. The prod schema differs. This is the second prod-schema rotation surprise in the project's history (the first was `80b730d`, the decimal-dollars trade schema). Worth noting that **demo schema parity is not load-bearing for prod readiness**.

---

## Step B integration: consensus external loader + sweep CLI (`47c15b0`, `54a2fa7`)

With Step A unblocked and the pilot ready to run, the parallel Step B work landed.

### Loader (`47c15b0`)

New `src/phantom/backtest/loaders/consensus_external.py`:
- `ExternalKlineSource(conn, symbol, interval, name)` — one source.
- `ConsensusLookup(price, contributing_sources, disagreement_bps, contributing_names)` — lookup result with disagreement metadata.
- `lookup_consensus_at(sources, target_ms, lookback_ms=5min)` — for each source, reads the most recent bar at-or-before `target_ms`; returns mean across all contributing sources plus max source-to-mean deviation in basis points. None if no source has data in the lookback window.

`generate_real_kalshi_windows` gains keyword-only `external_sources: list[ExternalKlineSource] | None = None`. Default `None` rebuilds the v1 single-Binance source from `binance_conn` — strictly backward-compatible with every Sprint 4 caller. `ExternalSnapshot.disagreement_bps` (previously hardcoded to 0) is now populated from the consensus lookup, so strategies can read `view.external.disagreement_bps` and skip wide-divergence windows.

10 new unit tests cover the consensus primitive; 4 integration tests cover the loader plumbing. 939→953 tests.

### Sweep CLI (`54a2fa7`)

`scripts/sweep_type1.py` gains `--coinbase-db PATH`. When set alongside `--kalshi-db`, the sweep opens the Coinbase DB read-only and passes `[binance, coinbase]` as the consensus source list. Empirically verified end-to-end on 1 day of v2 KXBTC15M data:

| Mode | Windows generated | Log line |
|---|---:|---|
| Without `--coinbase-db` | 96 | "external sources: binance only" |
| With `--coinbase-db data/coinbase.duckdb` | 96 | "external sources: binance + coinbase (consensus mean, ...)" |

Same window count (expected — windows are determined by Kalshi trades, not external). The cross-source consensus shifts per-window external prices and `disagreement_bps` is now a usable signal.

---

## 6h pilot launched

Session ended with the 6h Step A pilot running:

- Task ID: `bvyhp040b` (session-bound; dies if Claude session ends)
- Started: ~12:46 local (2026-05-18T16:46 UTC)
- Expected finish: ~18:46 local (6h)
- Heartbeat at ~9 min: accepted=83,020, live_conns=1, 22 Parquet partitions, 3.26 MB

Pilot is on track for ~3M ticks / ~130 MB over the 6 hours. Markets cycle every 15 min; each new active window triggers a worker spawn, each closed window triggers a worker stop. The capture script handles the discovery + lifecycle automatically.

---

## What the next session can run cold

1. **Verify pilot output is banked cleanly.** Check `data/orderbook/date=2026-05-18/` partitions count + per-market trade-count parity vs `/markets/trades` REST.
2. **Re-sweep Type 1 + Type 2 on the consensus external:**
   ```powershell
   uv run python scripts/sweep_type1.py `
       --kalshi-db data\kxbtc15m_v2.duckdb `
       --db data\binance.duckdb `
       --coinbase-db data\coinbase.duckdb `
       --start 2026-05-02 --end 2026-05-15 `
       --grid wide --worst-cohort-floor -5
   ```
   Expected: Type 1 likely still dead (page-cap artifact was the real cause), Type 2 worth a retest given the 11/24 cohort-bleed finding might shift with less-noisy external.
3. **Arb-detection strategy** on the banked orderbook data + consensus external — the actual Sprint 5 endgame.

---

## Lessons for future debugging

- **Silent drops are the worst bugs.** L2 dedupe's `if market is None or seq is None: return None` had no log, no counter. The frame-loss was invisible until the `compute_discovery_actions` heartbeat added per-cycle visibility into pool metrics. Worth surfacing more rejection paths through structured logging — even at debug level.
- **Bypass-probe → wrapper-probe → classifier-probe** is a clean way to triangulate a multi-layer pipeline. Each probe added one more component, kept the others identical, and rejected one hypothesis cleanly.
- **MockTransport / FakeWS tests verify code shape, not data shape.** When the wire format differs from the fixture's assumption, all tests stay green and prod silently misbehaves. Live smoke against the actual service should be part of every loader's acceptance.
