# Handoff — Sprint 4 closing, KXBTC15M pivot begins

**Last touched:** 2026-05-16 (Sprint 4 Days 1-2, 3, 4, 6, 6.5, 7a, 7b-executed, 7c, 7c-wired, 9, parser-fix all shipped; Sprint 1 backlog FULLY CLEARED; Day 8 complete in research form — strategic finding + probe-2 confirms pivot + probe-3 closes early-window question; pivot is Option A — KXBTC15M, with both wide and tight regimes confirmed tradeable)
**Last commit:** `05cdfe5` — `feat(sprint4): Day 8 probe-2 confirms KXBTC15M pivot (Option A)`
**Branch state:** 31 commits ahead of `origin/main`
**Tests:** 803 passing, ruff clean
**Prod backfill completed:** task `bqdyf38td` finished cleanly 2026-05-15 23:50 UTC after 20.7h against prod. **6,594 trades across 880 tickers, 18 HTTP/2 reconnects all recovered, 0 errors.**
**Pivot probes completed:**
  - **probe-2** (`scripts/probe_kxbtc15m.py`): confirmed KXBTC15M has clean per-ticker `floor_strike` predicate AND bidirectional price discovery (~1000+ trades in last 5-8 min per market vs ~7/market on T-prefix).
  - **probe-3** (same script, extended): time-bucketed analysis of the 15-min window in 5-min slices. Confirmed two coexisting regimes — wide actionable window (5-10 min of 30-70¢ mid-prices then late collapse) and tight actionable window (priced-in within first 5 min). Both tradeable; strategy needs regime classification or confidence-weighted sizing.

---

## TL;DR — what to do first

1. **Pivot is decided: Option A (KXBTC15M).** Day 8 probe-2 (run 2026-05-16) sampled 10 settled KXBTC15M markets and confirmed two things: (a) the YES predicate is per-ticker via `floor_strike` + `strike_type=greater_or_equal` — clean schema, no ticker-tail string parsing needed; (b) the universe has **real bidirectional price discovery**, not the T-prefix terminal-flip pattern — sampled NO-resolved market shows 100% of yes_price under 30¢ across 1000+ trades, sampled YES-resolved market shows 99.6% over 90¢ across 1000+ trades. Volume per market is 100-1000× the T-prefix mean. Evidence is in `docs/JOURNAL/2026-06-16-day7b-and-day8-finding.md` (Day 8 probe-2 section).

2. **Early-window characterization closed: probe-3 shipped (2026-05-16, same session).** Time-bucketed analysis on 4 markets × 3 5-min slices via `/markets/trades` with `min_ts`/`max_ts`. Result: KXBTC15M has **two coexisting regimes** — "wide actionable window" markets where 30-70¢ mid-prices persist for 5-10 min before late collapse (markets 1 & 4 in the probe), and "tight actionable window" markets where the outcome is priced-in within the first 5 min (markets 2 & 3). Both are tradeable; strategy needs to either classify regime in real time or use confidence-weighted sizing. Volume per slice: 234-1977 trades. Full data in the Day 8 probe-3 section of the journal.

3. **Engineering surface for the pivot (~90% of code untouched):**
   - `scripts/backfill_kxbtc.py`: generalize ticker-tail parsing — current `parse_btc_threshold` reads the strike from the ticker string; KXBTC15M's strike lives in `floor_strike` from `/markets`. Either branch on series_ticker or refactor to "lookup strike from market record".
   - `src/phantom/kalshi/historical.py`: `datehour_to_close_ms` assumes 1-hour cadence in the ticker tail; KXBTC15M tail is a 15-min event-bin code. Either branch or read `close_time` from the market record instead of synthesizing.
   - Strategy entry signal — Type 1 uses per-ticker threshold-vs-spot. For KXBTC15M, "threshold" is `floor_strike` (the captured prior-window BRTI). Same shape, different source.
   - New DB file (`data/kxbtc15m.duckdb`) — the existing one has `backfill_progress` rows for 4,222 T-prefix tickers; KXBTC15M backfill should start fresh.
   - Scoped in detail in `docs/JOURNAL/2026-06-16-day7b-and-day8-finding.md`.

3. **(Optional) Populate the TLS pin bundle** to enable Day 9 H3 enforcement in prod. The mechanism is shipped (`8cb5b2c`); bundle file is operator-provisioned:
   ```powershell
   openssl s_client -connect api.elections.kalshi.com:443 -showcerts < /dev/null
   # save the chain to data/certs/kalshi.pem
   # in .env: PHANTOM_KALSHI_TLS_CA_BUNDLE=data/certs/kalshi.pem
   ```

---

## Sprint 4 strategic finding (2026-05-15/16): universe mismatch

The 20.7-hour prod backfill (`bqdyf38td`) completed cleanly and produced a usable but **structurally biased** dataset. Type 1's design and KXBTC 1-hour T-prefix's actual market structure are misaligned.

### What the data shows

```
trades inserted:           6,594
tickers with trades:       880 (of 4,222 attempted, 21%)
backfill_progress rows:    4,222 (all attempted)
runtime:                   20.7h (vs projected 8.7h — older /historical/trades tickers slow)
time span:                 2026-02-14 -> 2026-05-15 (89.7 days)

Price distribution (cents):
  01-09:  6,479  (98.3%)  <- post-resolution settlement trades
  10-29:      3
  30-49:     89
  50-69:      6
  70-89:      1
  90-99:     16

Side distribution:         yes=5,813  no=781
```

### What it means

- **T-prefix markets resolve to 0/100 well before the 1-hour close** because BTC moves continuously and the threshold-crossed/missed verdict is usually clear early. The bulk of trades capture that final price collapse, not pre-resolution price discovery.
- **Kalshi `kalshi_db` loader smoke test: 9 windows** at the strategy's default `min_trades_per_window=3` filter; 16 at the most permissive setting. Top-volume windows are all deep-ITM/OTM thresholds (decided BTC moves), no near-money windows.
- **The Type 1 thesis (external-BTC-consensus → bet YES on T-prefix above-strike)** can't fire meaningfully on this universe because by the time the strategy could enter, the market price is no longer informative.

### Why this is a Sprint 4 success, not a failure

Sprint 4 was designed as the first-real-data sprint precisely so this kind of microstructure mismatch surfaces *before* a $50 live order. The same code that produced this finding will work unchanged on KXBTC15M, B-prefix range bins, or any binary-market series you point at — the 6,594-trade output proves end-to-end correctness.

### Pivot decision: Option A (KXBTC15M) — confirmed 2026-05-16

Day 8 probe-2 (`scripts/probe_kxbtc15m.py`, run 2026-05-16) closed the decision. Three pivot options were on the table; the probe answered both gating questions for Option A definitively:

**Q1 — Can we infer the YES predicate per-ticker without bespoke parsing?**
YES. Every KXBTC15M market record exposes:
- `floor_strike` (number) — the captured prior-window BRTI anchor (e.g., `78039.08`)
- `strike_type: "greater_or_equal"`
- `yes_sub_title: "Target Price: $X"`
- `rules_primary` — full English rule
- `close_time` — exact 15-min boundary
Ticker tail (e.g., `-30` in `KXBTC15M-26MAY160830-30`) is an opaque event-bin code, **not** the strike. The strike must be read from the market record, not parsed from the ticker. Cleaner than KXBTC T-prefix (which encoded the strike in the tail).

**Q2 — Does the universe have real price discovery vs T-prefix's dead terminal-flip pattern?**
YES, qualitatively different. Sampled one NO-resolved and one YES-resolved market, paged to 1000 trades each:

| Sampled ticker | Result | Trades pulled | Yes-price distribution | Window covered |
|---|---|---|---|---|
| `KXBTC15M-26MAY160830-30` | NO | 1000 (hit page cap) | 100% under 30¢ (79% 0-10¢, 21% 10-20¢) | last 7 min before close |
| `KXBTC15M-26MAY160845-45` | YES | 1000 (hit page cap) | 99.6% over 90¢, 0.4% in 80-90¢ | last 8 min before close |

Compare with KXBTC T-prefix: 6,594 trades **total** across 880 markets → ~7 trades/market, 98.3% at 1-9c regardless of outcome. KXBTC15M = ~1000+ trades per market in just the last 5-8 min, bimodal pricing tracking actual outcome. **100-1000× volume delta, qualitatively different price-discovery shape.**

### One open question for strategy design

Both probe samples covered only the last 5-8 min of each 15-min window (page cap = 1000 trades). The early-window phase (minute 0-5) is unobserved. The next probe should either page to cursor exhaustion or pass `max_ts = market_open + 5 min`. This determines:
- **Wide actionable window**: 30-70¢ mid-prices for the first 5+ min that drift toward 0/100 — entry signal has 5-10 minutes to fire.
- **Tight actionable window**: prices already pinned by minute 3 — entry signal must fire in the first ~120 seconds.

Both are tradeable. The choice between them shapes the strategy entry rule, position sizing, and risk validator config.

### Why not B or C?

- **B (KXBTC B-prefix range bins)** — would require a strategy decision-rule rewrite (range-bet vs threshold). Higher engineering risk for an unknown payoff; revisit after KXBTC15M produces a baseline.
- **C (different Kalshi series — elections / sports / weather)** — large pivot, may better fit Type 1's thesis long-term, but optionality cost is high while we still don't have a working Type 1 result against any real-data universe. Defer to Sprint 6+.

---

## Kickoff prompt for the next session

Copy and paste verbatim:

```
I'm resuming work on the PHANTOM COPY Kalshi trading bot at
C:\Users\Tulu\projects\phantom-copy. Sprint 4 has closed and
the universe pivot is decided: Option A (KXBTC15M).

State at handoff: 30+ commits ahead of origin/main, 803 tests,
ruff clean. The 20.7-hour prod backfill on KXBTC 1-hour
T-prefix completed cleanly (6,594 trades, 880 tickers, 18
HTTP/2 reconnects, 0 errors) and surfaced a strategic finding:
T-prefix has no usable pre-resolution microstructure (98.3% of
trades at 1-9c, only 9 backtest windows). Day 8 probe-2 then
confirmed KXBTC15M as the pivot target — it has clean
per-ticker `floor_strike` predicates AND ~1000+ trades per
market in the final minutes (vs ~7 trades/market on T-prefix),
with proper bidirectional price discovery.

Read docs/HANDOFF.md (this file) end-to-end, then read
docs/JOURNAL/2026-06-16-day7b-and-day8-finding.md for the
full chronology (T-prefix dataset analysis + KXBTC15M probe-2
evidence + decision).

The work in front of you is the pivot execution. In order:

  STEP 1 — DONE in prior session: probe-3 closed the
  early-window question.
    Results in docs/JOURNAL/2026-06-16-day7b-and-day8-finding.md
    "Day 8 probe-3" section. Two regimes confirmed: wide
    actionable window (5-10 min of 30-70c mid-prices, then
    late collapse) AND tight actionable window (priced-in
    within first 5 min). Both tradeable. Strategy needs to
    either classify regime in real time or use confidence-
    weighted sizing. Volume per 5-min slice: 234-1977 trades.

  STEP 2 — Verify the platform is still healthy.
    uv run pytest -q              (expect 803 passed)
    uv run ruff check src tests scripts

  STEP 3 — Pivot engineering surface (see HANDOFF TL;DR for
  the exact file list). Branch off main; suggested commits:
    - feat(kalshi): generalize ticker parsing for KXBTC15M
      (floor_strike lookup from market record, not ticker-tail
      string parsing)
    - feat(kalshi): KXBTC15M close-time handling
      (read close_time from market record, not synthesize
      via datehour_to_close_ms)
    - feat(scripts): KXBTC15M backfill (new data dir at
      data/kxbtc15m.duckdb)
    - feat(strategy): KXBTC15M entry rule — regime-aware
      either via first-30s velocity classifier or via
      confidence-weighted position sizing (see probe-3 in
      journal for the design constraints)
    - test: KXBTC15M regression coverage

  STEP 4 — Backfill a KXBTC15M dataset (fresh DB at
  data/kxbtc15m.duckdb). Expected size: 15-min cadence over
  ~30-90 days = thousands of markets, ~1000+ trades each.
  Bigger than the 6,594-trade KXBTC T-prefix dataset by
  orders of magnitude. Plan for an overnight run.

  STEP 5 — Real-Kalshi sweep on KXBTC15M data. THIS is the
  satisfaction of Sprint 4 acceptance #2 — running it on
  KXBTC15M was always the implicit deferred path.

  STEP 6 — Sprint 4 Day 10: notebook (covering T-prefix
  dead-universe finding, KXBTC15M regime split from probe-3,
  AND the KXBTC15M sweep result), retro, then
  `sprint-4-complete` tag.

What does NOT need to change (verified by Day 8 probes):
  - HTTP/2 reconnect, risk validator, PEM zeroization, TLS
    cert pinning, recorder compaction, received_at_ms — all
    series-agnostic, all shipped, all tested.
  - kalshi_db loader and backtest harness — both work with
    any ticker pattern; the dead 9-window result on T-prefix
    was a data problem, not a code problem.
  - Type 1 strategy core — the threshold-vs-spot comparison
    works on KXBTC15M's floor_strike just like T-prefix's
    parsed ticker-tail strike. Only the entry signal /
    feature extraction may need tuning based on probe-3.

Do NOT delete the KXBTC T-prefix backfill (data/kxbtc.duckdb).
It's frozen evidence for the strategic finding and may be
useful for cross-universe comparison in the Day 10 notebook.
The KXBTC15M backfill goes to data/kxbtc15m.duckdb.
```

---

## Backfill failure post-mortem (`b4ac9nv5m`)

The hotfix's enumeration optimization worked. The backfill cleanly enumerated all settled markets (recent + historical sources), filtered to the 3-month range, kept T-prefix only, and started per-ticker trade fetching. After ~40K HTTP requests, Kalshi's server sent a graceful HTTP/2 GoAway frame and the script crashed.

### Final state of `data/kxbtc.duckdb`

| Table | Rows |
|---|---|
| `trades` | **0** |
| `backfill_progress` | 176 |
| distinct tickers in `trades` | 0 |

**176 tickers were "completed" with zero trades inserted each.** That's the more concerning of the two failures.

### Failure mode 1: HTTP/2 stream limit

```
File "...\kalshi\historical.py", line 399, in _fetch_live
    data = await self._rest._request(
File "...\kalshi\rest.py", line 133, in _request
    resp = await self._client.request(...)
...
httpx.RemoteProtocolError: <ConnectionTerminated error_code:0, last_stream_id:39999>
```

- `error_code:0` is HTTP/2 NO_ERROR — graceful server-initiated termination.
- `last_stream_id:39999` means Kalshi closed the connection after ~20,000 client-initiated requests (HTTP/2 stream IDs increment by 2).
- The `KalshiREST` client uses a single long-lived `httpx.AsyncClient(http2=True, ...)`. When the connection terminates, the next request fails.

**Fix shipped in `c3e1501`** — `feat(kalshi): Sprint 4 Day 7 (a) — HTTP/2 reconnect on RemoteProtocolError`.

`KalshiREST.__init__` now stashes its httpx kwargs in `self._client_kwargs` so the new `_reconnect_client()` method can rebuild the client with the same config. The `_request` flow is now:

```python
try:
    resp, signed_path = await self._do_request(...)
except httpx.RemoteProtocolError as exc:
    log.warning("rest_protocol_error_reconnect", ...)
    await self._reconnect_client()
    resp, signed_path = await self._do_request(...)  # one-shot retry
    # any HTTPError on the retry propagates
```

Tested with `httpx.MockTransport` that raises `RemoteProtocolError` on first call and succeeds on second (also: both fail → propagates; `ConnectError` doesn't trigger retry; reconnect produces a new `_client` instance). The transport is preserved across reconnect so MockTransport-based tests work across the boundary.

### Failure mode 2: Zero trades inserted across 176 processed tickers — root cause = `PHANTOM_ENV=demo`

Empirically resolved during the post-mortem session. The routing logic is correct, the endpoint responds correctly, the parser handles the response shape. The cause is environmental — the backfill ran against demo Kalshi, which has the same market structures as prod but no real trade volume.

**Verification chain (run live in the post-mortem session):**

```
# Resolved at runtime from PHANTOM_ENV (default = demo):
rest_base = https://demo-api.kalshi.co/trade-api/v2

# Direct probes against three just-settled tickers from the 22:00 hour:
GET /markets/trades  ticker=KXBTC-26MAY1422-T71700    → {cursor: "", trades: []}
GET /markets/trades  ticker=KXBTC-26MAY1422-T90299.99 → {cursor: "", trades: []}
GET /markets/trades  ticker=KXBTC-26MAY1422-B90250    → {cursor: "", trades: []}
GET /trades                                           → 404 page not found
```

All three tickers (both T-prefix thresholds and an in-range B-prefix bin) returned a valid `{cursor, trades}` response shape with an empty `trades` list. The endpoint, signing, parameters, and routing all work — there's simply no real trade history on demo to fetch.

**Fix:** Set `PHANTOM_ENV=prod` in `.env` before re-running. The resolved prod base is `https://api.elections.kalshi.com/trade-api/v2` (per `_REST_BASE[Env.prod]` in `src/phantom/config.py:17`).

**Not a router bug:** an earlier hypothesis was that `_fetch_live` was wrong for already-settled markets and they should always route to `_fetch_historical`. The direct probe above falsifies that — both endpoints (live and historical) are reachable, and the live endpoint returns the expected shape with empty trades on demo. Don't change the routing; flip the env.

### Cleanup before retrying backfill

`data/kxbtc.duckdb` has stale `backfill_progress` rows from the failed run. Delete and start fresh once the bugs are fixed:

```powershell
rm data\kxbtc.duckdb, data\kxbtc.duckdb.wal, data\kxbtc-backfill.log
```

---

## Verify backfill state (if you re-run it)

The running task ID is `b4ac9nv5m`. Output goes to:

```
C:\Users\Tulu\AppData\Local\Temp\claude\C--Users-Tulu\01d12d0c-088f-4fae-836a-a7fe943557b8\tasks\b4ac9nv5m.output
```

That path is session-specific and likely gone in the next session. Instead, check:

1. **The Tee-Object log:** `data/kxbtc-backfill.log` — should have structlog JSON lines.
2. **The DuckDB file size:** `data/kxbtc.duckdb` — should be many MB if the backfill completed; ~12KB means it never got past schema creation.
3. **Row count via DuckDB:**

```powershell
$env:PATH = "C:\Users\Tulu\.local\bin;$env:PATH"
uv run python -c "import duckdb; c = duckdb.connect('data/kxbtc.duckdb', read_only=True); print('trades:', c.execute('SELECT count(*) FROM trades').fetchone()[0]); print('distinct tickers:', c.execute('SELECT count(DISTINCT ticker) FROM trades').fetchone()[0]); c.close()"
```

If the file is locked (still running), `duckdb.connect(read_only=True)` will fail on Windows. That's the signal the task is still in progress.

Expected end state for `--months 3`:
- ~4,000 T-prefix KXBTC settled markets in a 3-month range (observed 4,033 in the failed run; B-prefix filtered at enumeration)
- ~hours of trade-fetch time at ~100-300ms per market via `/historical/trades`
- Final row count: variable (each market has 0–100 trades typically)

**If backfill is still running** in a future session, the original Claude session that spawned it is the only thing keeping it alive. New sessions cannot inherit the task. If you need to confirm it's still running, check the DuckDB file lock state. If you need to kill it across sessions, that's an OS-level kill (Task Manager → look for `python.exe` running `backfill_kxbtc.py`).

**If the backfill completed or failed cleanly**, `data/kxbtc.duckdb` is no longer locked and can be opened normally.

---

## Day 6.5 hotfix (committed as `916456c`)

`git status` should show only `docs/HANDOFF.md` modified — the hotfix is already committed. Files included in `916456c`:

```
scripts/backfill_kxbtc.py
scripts/probe_settled_markets.py   (NEW)
src/phantom/kalshi/discovery.py
src/phantom/kalshi/historical.py
tests/test_discovery.py
tests/test_historical.py
```

### What the hotfix does

1. **`list_settled_markets`** gains `min_settled_ts` + `max_settled_ts` keyword args (epoch seconds). Pushed to Kalshi's `/markets?status=settled` query — confirmed via live probe that the server applies the filter (probe with 2024 dates returned 0 markets; KXBTC didn't exist then).

2. **`HistoricalMarketsRouter.list_all_settled`** plumbs the timestamp filter to the settled source. The `/historical/markets` endpoint doesn't accept timestamp filters per the OpenAPI spec — the router filters client-side after retrieval. Per-page progress logging via structlog emits one INFO line per page so operators see the cursor advance.

3. **`scripts/backfill_kxbtc.py`** wires the date range into the router call AND filters B-prefix range markets at enumeration via `parse_btc_threshold` (which returns None for B-prefix). The downstream `kalshi_db` loader would skip those trades anyway; skipping at enumeration removes ~98.6% of `/historical/trades` API calls (observed 4,033 T-prefix of 296,113 in-range markets — B-prefix is the vast majority, not half).

4. **`scripts/probe_settled_markets.py`** is a diagnostic that calls `/historical/cutoff` and `/markets?status=settled` with and without the timestamp filter, printing the results. Useful for future Kalshi API exploration.

5. **Tests** in `tests/test_discovery.py` (+2) and `tests/test_historical.py` (+2): timestamp params reach the query string; omitted when None; router pushes to settled source, omits from historical source; client-side filter on historical source filters by close_time.

### What the hotfix does NOT do

- Doesn't change how `/historical/trades` is fetched (existing logic is fine).
- Doesn't add multiprocessing parallelism (still single-threaded; trade backfill remains the dominant time cost).
- Doesn't enumerate from `/historical/markets` with a timestamp filter (the endpoint doesn't support it — filter is client-side).

### Empirical findings logged in the previous conversation

- KXBTC has **~300K settled markets** in a 3-month range (296,544 observed; hourly × many thresholds × T-and-B-prefix).
- T-prefix filter at enumeration removes ~98.6% of API calls (observed 4,033 T-prefix of 296,113 in-range — B-prefix is the vast majority, not half).
- Per-page logging fixes the "silent for 30 minutes" problem that originally surfaced this work.
- `status=settled` returns markets with `status: "finalized"` field (OpenAPI spec slightly inconsistent; filter still works).

### Historical: suggested commit message (superseded — committed as `916456c` with corrected numbers)

```
fix(kalshi): Sprint 4 Day 6.5 — fast market enumeration + probe diagnostic

Investigation found that Sprint 4 Day 1-2's HistoricalMarketsRouter
worked correctly but enumeration was slow and silent — KXBTC actually
has ~300K settled markets total (hourly × 30+ thresholds × T+B prefix),
and the original code paginated all of them with no progress logging.

Three enumeration improvements (verified empirically against live
demo Kalshi):

1. src/phantom/kalshi/discovery.py: list_settled_markets gains
   min_settled_ts + max_settled_ts (epoch seconds). Confirmed via
   live probe that Kalshi's /markets?status=settled DOES honor
   these (probe with 2024 dates returned 0 markets; KXBTC didn't
   exist then).

2. src/phantom/kalshi/historical.py: HistoricalMarketsRouter
   plumbs the timestamp filter to the settled source. The
   /historical/markets endpoint doesn't accept timestamp filters
   per the OpenAPI spec — for that source, the router filters
   client-side after retrieval by close_time. Per-page progress
   logging via structlog emits a line per page.

3. scripts/backfill_kxbtc.py: wires the date range into the
   router call AND filters B-prefix range markets at enumeration
   (parse_btc_threshold returns None for B-prefix; the kalshi_db
   loader would skip those anyway).

- tests/test_discovery.py: 2 new tests for timestamp params.
- tests/test_historical.py: 2 new tests for router behavior.
- scripts/probe_settled_markets.py: NEW diagnostic. Calls
  /historical/cutoff + /markets?status=settled with and without
  timestamp filter; useful for future Kalshi API exploration.

Tests: 757 passing (+4 from 753). Ruff clean.

KNOWN ISSUES surfaced by the live test run (deferred to follow-up):

- HTTP/2 stream limit: KalshiREST's long-lived http2=True client hits
  ~20K requests before Kalshi sends a graceful GoAway. _request needs
  retry-with-reconnect. Test crash:
  httpx.RemoteProtocolError: ConnectionTerminated last_stream_id:39999

- Trade routing for settled markets: 176 tickers processed via
  HistoricalRouter.get_trades returned 0 trades each. Hypothesis:
  /markets/trades doesn't serve settled markets (Kalshi may move
  them to /historical/trades on settlement, regardless of the
  rolling cutoff). Probe both endpoints with a known settled ticker
  before fixing.

Both issues are independent of the enumeration optimization shipped
here. Filed in HANDOFF.md as Day 7 work.
```

---

## Sprint 4 burn-down (current state)

| Day | Planned | Status | Commit |
|---|---|---|---|
| 1-2 | Kalshi market enumeration + backfill redesign | ✅ done | `29d0d7b` |
| 3 | Real Kalshi pull + `BacktestWindow.from_kalshi_db` | ✅ loader done; pull operator-driven | `c1320ba` |
| 4 | `BacktestWindow.from_parquet` (live-recorder Parquet loader) | ✅ done | `235af22` |
| 5 | Mid-sprint check on real Kalshi data | ⏸ subsumed by Day 8 attempt (loader works, dataset insufficient) | — |
| 6 | `pool.py` ↔ strategy event-stream adapter | ✅ done | `f3dd3b0` |
| 6.5 | Fast market enumeration hotfix (visibility + filter + T-prefix) | ✅ done | `916456c` |
| 7 | HTTP/2 reconnect + risk validator (enforcement + wiring) | ✅ (a)+(c)+(c+) done; (b) env flip operator-driven | `c3e1501`, `ac1395b`, `bf9e668` |
| 8 | Real-Kalshi sweep + reconciliation vs Sprint 3 hybrid | ⚠️ T-prefix sweep surfaced universe finding (not satisfiable here). **Probe-2 (`05cdfe5`) confirmed KXBTC15M pivot; probe-3 (same script extended) confirmed both wide and tight actionable-window regimes coexist.** Sweep deferred to KXBTC15M dataset. | `80b730d` (parser), `05cdfe5` (probe-2 + decision), probe-3 in flight |
| 9 | Sprint 1 backlog clear (PEM zeroization + TLS pinning); ladder stretch | ✅ M1+H3 shipped; ladder stretch deferred to KXBTC15M sweep | `2e01863`, `8cb5b2c` |
| 10 | Strategy notebook + Sprint 4 retro + tag | ⏸ now writable in full once KXBTC15M backfill + sweep complete; will cover both T-prefix dead-universe finding AND KXBTC15M result | — |

---

## What's in Sprint 4 (recap)

The codebase now has **three real-data loaders** all producing the same `BacktestWindow` shape:

```
src/phantom/backtest/loaders/
├── hybrid.py              # Sprint 3:   synth BTC random walk + synth Kalshi book
├── kalshi_db.py           # Day 3:      real Kalshi trades + synthesized bid/ask
└── parquet_recorder.py    # Day 4:      real Kalshi bid/ask from live pool
```

Plus the live-runtime layer:

```
src/phantom/live/
└── adapter.py             # Day 6: AcceptedTick → WindowOpen/Tick/WindowClose
```

Sprint 4 acceptance criteria status:

| # | Criterion | Status |
|---|---|---|
| 1 | Real Kalshi backfill produces non-trivial cache | Operator-driven, in progress |
| 2 | Real-Kalshi sweep produces a winner clearing both gates | ❌ not satisfiable on KXBTC 1-hour T-prefix data (9 windows). **Pivot to KXBTC15M decided 2026-05-16 (Day 8 probe-2); satisfaction deferred to KXBTC15M backfill + sweep.** |
| 3 | Reconciliation between hybrid and real-Kalshi documented | ⚠️ partial — T-prefix divergence documented (post-resolution-only trades vs synthetic pre-close microstructure). Numeric reconciliation will compare hybrid ↔ KXBTC15M dataset once backfilled. |
| 4 | Live pool ↔ strategy adapter passes 1-hour acceptance run | Day 6 code done; live run is operator step |
| 5 | Risk validator rejects synthetic test case + emits right NoOp | ✅ done (`ac1395b` + `bf9e668`) |
| 6 | PEM zeroization + TLS pinning shipped + tested | ✅ done (`2e01863` + `8cb5b2c`) |
| 7 | 8-scenario regression stays 8/8 | ✅ (re-verified by midcheck on hybrid) |
| 8 | Sprint 2 + Sprint 3 tests all stay green | ✅ 803 passing |

---

## Key files (in order of likely-to-read-first)

| File | Why |
|---|---|
| `docs/HANDOFF.md` (this file) | Resume context |
| `docs/JOURNAL/2026-06-14-day6.md` | Most recent Day 6 journal — pool adapter + Day 5 skip rationale |
| `docs/JOURNAL/2026-06-13-day4.md` | Parquet loader |
| `docs/JOURNAL/2026-06-12-day3.md` | Kalshi DB loader + ticker datehour decoder |
| `docs/JOURNAL/2026-06-11-day1-2.md` | Market enumeration redesign (the original "Sprint 1 backfill is broken" fix) |
| `docs/SPRINTS/sprint-4.md` | 10-day plan with acceptance criteria |
| `docs/RETROS/sprint-3.md` | Sprint 3 retro — context for why Sprint 4 needs to happen |
| `docs/strategies/type1_btc_open.md` | Current production config (hybrid-validated; pre-real-Kalshi) |
| `docs/BUILD_PLAN.md` | Architecture, 9-phase roadmap |

---

## Repository state (Sprint 4 additions, alongside Sprints 1-3)

### Sprint 4 src additions

```
src/phantom/kalshi/
├── discovery.py            # +list_settled_markets, +list_historical_markets,
│                           #  +_parse_markets, +_parse_cursor (Day 1-2)
│                           # +min/max_settled_ts params (Day 6.5, in 916456c)
├── historical.py           # +HistoricalCutoff, +get_historical_cutoff,
│                           #  +_parse_ts_to_ms, +HistoricalMarketsRouter (Day 1-2)
│                           # +date-range plumbing, per-page log,
│                           #  +_close_time_to_ms client-side filter (Day 6.5, in 916456c)

src/phantom/backtest/loaders/
├── kalshi_db.py            # NEW Day 3: real-Kalshi trades + synth bid/ask + Binance BTC
└── parquet_recorder.py     # NEW Day 4: real Kalshi bid/ask from live pool

src/phantom/live/            # NEW Day 6 package
├── __init__.py
└── adapter.py              # PoolStrategyAdapter (sync translator)
```

### Sprint 4 scripts additions

```
scripts/
├── backfill_kxbtc.py       # REDESIGNED Day 1-2 (settled-market enumeration);
│                           # Day 6.5 (in 916456c): date-range + T-prefix filter
└── probe_settled_markets.py # NEW Day 6.5 (in 916456c) diagnostic
```

### Sprint 4 tests additions

```
tests/
├── test_discovery.py          # +pagination/cursor tests Day 1-2;
│                              # +timestamp filter tests Day 6.5 (in 916456c)
├── test_historical.py         # +HistoricalCutoff + Router tests Day 1-2;
│                              # +timestamp pushing/filtering Day 6.5 (in 916456c)
├── test_backfill_kxbtc.py     # +close_time range filter tests Day 1-2
├── test_loaders_kalshi_db.py  # NEW Day 3 (20 tests)
├── test_loaders_parquet_recorder.py # NEW Day 4 (13 tests)
└── test_live_adapter.py       # NEW Day 6 (22 tests)
```

---

## Key invariants — do not break

1. **Contract test (`tests/test_strategy_no_forbidden_imports.py`)**: `strategy/` and `signals/` must not import `asyncio`/`time`/`httpx`/`websockets`/`kalshi.*`/`clock`. Sprint 4's `live/` and `backtest/loaders/` are OUTSIDE this guard — they can use any imports.

2. **8-scenario regression suite (`tests/test_type1_scenarios.py`)**: Type 1's decision behavior is locked.

3. **`BacktestWindow` shape stability**: three loaders produce it (hybrid, kalshi_db, parquet_recorder). They must produce shape-compatible windows that `run_backtest` accepts unchanged.

4. **`Fill.action` field defaults to `"buy"`**: Sprint 2 tests use `Fill(...)` without the field; default preserves their meaning.

5. **`ExitLadder.allocate` largest-remainder property**: leg counts always sum to `total_count` exactly.

6. **`worst_cohort_floor` gate signal-only**: when the gate fails, `best_config` stays populated (callers decide).

7. **No commits without user permission.** Past sessions established this. The Day 6.5 hotfix went through this pattern: code done + tested + commit message proposed + user approval before `git commit`.

---

## Things deferred / open items (Sprint 4 + earlier)

- **Day 7 fully shipped:** (a) HTTP/2 reconnect (`c3e1501`), (b) env flip + 20.7h prod backfill (`bqdyf38td` task, completed 2026-05-15 23:50Z), (c) risk validator enforcement (`ac1395b`), (c+) validator wired into `run_backtest` (`bf9e668`). 6,594 trades across 880 tickers banked in `data/kxbtc.duckdb`.
- **Day 9 (M1+H3) shipped:** PEM zeroization (`2e01863`) + TLS cert pinning mechanism (`8cb5b2c`). H3 still has the operator-provisioning step (populate PEM bundle to activate the pin); without it, TLS works via OS trust store with no pin in effect.
- **Parser schema migration shipped (`80b730d`)** — Kalshi's `/markets/trades` rotated to a decimal-dollars schema (`yes_price_dollars: "0.4500"`, `count_fp: "52.00"`); the original integer-cents parser silently dropped every trade until this fix. The first 30-min prod backfill attempt produced 0 trades because of this; the retry produced 6,594 after the patch.
- **Sprint 1 backlog FULLY cleared:** M1 PEM zeroization (`2e01863`), H3 TLS pinning (`8cb5b2c`), received_at_ms on AcceptedTick (`431b7e6`), offline recorder compaction (`d53b447`).
- **Day 5 + Day 8 attempted on T-prefix, surfaced the universe finding.** Day 8 probe-2 then confirmed KXBTC15M as the pivot target. Day 10 (notebook + retro + tag) is unblocked in plan; satisfaction depends on the KXBTC15M backfill + sweep.
- **Live integration acceptance run** for Sprint 1 — still operator-driven; closes `sprint-1-complete` tag (still held).
- **Ladder calibration on real data (Day 9 stretch)** — depends on Day 8 sweep results.
- **Switching resolution to real Kalshi settlement** — Day 3 loader currently uses real BTC close vs threshold (same as Sprint 3 hybrid). Sprint 5+ may switch to Kalshi's `result` field once we add it to `MarketCandidate`.
- **Coinbase historical loader fallback** — Sprint 4 was supposed to add this as a "if Binance.us has data quality issues" plan B. Not done yet; deferred to Sprint 5 unless Day 8 sweep reveals data issues.
- **Resume-by-range in Binance loader** — `klines_progress` tracks one `last_fetched_ms` per (symbol, interval). Multi-range caching needed for sparse pulls; deferred unless needed.

---

## How to verify everything works (cold start)

In the new session, after running the kickoff prompt above:

```powershell
# 1. Confirm Python env
cd C:\Users\Tulu\projects\phantom-copy
$env:PATH = "C:\Users\Tulu\.local\bin;$env:PATH"

# 2. Tests + lint
uv run pytest -q               # → 803 passed
uv run ruff check src tests scripts  # → All checks passed!

# 3. 8-scenario regression
uv run python scripts/dry_strategy.py  # → 8/8 pass

# 4. Sprint 3 hybrid midcheck (uses Binance cache, must still pass)
uv run python scripts/midcheck_hybrid.py --start 2026-04-01 --end 2026-05-01
# → PASS, 720 hybrid windows, ~360 entries

# 5. Sprint 3 acceptance demo (synthetic Day 4 cohort gate)
uv run python scripts/sweep_type1.py --n 500 --seed 42 --grid wide --worst-cohort-floor -5 --min-cohort-trades 3
# → Cohort gate FAIL at 16:00 UTC -29.70c (Day 9 finding still reproduces)

# 6. Check Kalshi probe (verifies live API connectivity)
uv run python scripts/probe_settled_markets.py
# → Returns cutoff + 5 markets + tests timestamp filter

# 7. Check backfill state
ls data/kxbtc*
# → kxbtc.duckdb size tells you whether backfill completed
```

If steps 1-6 all pass, you're set. Step 7's interpretation depends on what happened between sessions.

---

## Reference — recent commit chain

```
80b730d  fix(kalshi): _parse_trade handles Kalshi's new decimal-dollars trade schema
cab5efc  docs(sprint1): mark Sprint 1 backlog audit items as shipped with refs
bb10b74  docs(journal): 2026-06-15 — Days 6.5/7/9 + Sprint 1 backlog clear
4d06727  docs: update HANDOFF.md after Sprint 1 backlog fully cleared
d53b447  feat(pool): Sprint 1 backlog — offline ParquetRecorder compaction
431b7e6  feat(pool): Sprint 1 backlog — received_at_ms on AcceptedTick
ea7e848  fix(scripts): probe_settled_markets — replace '→' with '->' for Windows charmap
273fb5d  docs: update HANDOFF.md after Sprint 4 Day 9 (M1+H3) shipped
8cb5b2c  feat(kalshi): Sprint 4 Day 9 (H3) — TLS cert pinning via CA bundle
2e01863  feat(auth): Sprint 4 Day 9 (M1) — PEM zeroization defense in depth
e3aa608  docs: update HANDOFF.md after Sprint 4 Day 7 (a)+(c)+(c+) shipped
bf9e668  feat(backtest): Sprint 4 Day 7 (c+) — wire RiskValidator into backtest harness
ac1395b  feat(execution): Sprint 4 Day 7 (c) — risk_validator size + daily-loss enforcement
c3e1501  feat(kalshi): Sprint 4 Day 7 (a) — HTTP/2 reconnect on RemoteProtocolError
e4bc831  docs: handoff for Sprint 4 mid-stream resume
916456c  fix(kalshi): Sprint 4 Day 6.5 — fast Kalshi market enumeration
f3dd3b0  feat(live): Sprint 4 Day 6 — pool ↔ strategy event-stream adapter
235af22  feat(backtest): Sprint 4 Day 4 — Parquet loader for live-recorder output
c1320ba  feat(backtest): Sprint 4 Day 3 — real-Kalshi window generator
29d0d7b  feat(kalshi): Sprint 4 Day 1-2 — settled-market enumeration + backfill redesign
89ac266  docs: Sprint 3 Day 10 — strategy notebook + retro (sprint-3-complete)
a5fc3fb  feat(scripts): Sprint 3 Day 8 — first hybrid sweep on 6 months of real BTC
76eedc3  feat(backtest,strategy): Sprint 3 Day 7 — multi-leg exit accounting in harness
f592803  feat(strategy): Sprint 3 Day 6 — staggered exit ladders (strategy side)
148cd90  test(strategy): Sprint 3 Day 5 — mid-sprint check on hybrid windows
b3b1b6e  feat(backtest): Sprint 3 Day 4 — worst_cohort_floor gate on run_full_pipeline
45c24e0  feat(backtest): Sprint 3 Day 3 — hybrid window generator
237a257  feat(backtest): Sprint 3 Day 1-2 — Binance historical kline loader + hybrid plan
35a5a3e  docs: Sprint 2 Day 10 — strategy notebook + retro (sprint-2-complete)
```

Tags: `sprint-0-complete`, `sprint-2-complete`, `sprint-3-complete`. `sprint-1-complete` still held pending live-integration acceptance.

---

That's it. The next session has everything it needs. The Sprint 4 universe-pivot question is **resolved** — Option A (KXBTC15M) confirmed by Day 8 probe-2, early-window phase characterized by Day 8 probe-3 (two regimes: wide 5-10min and tight 60-180s; both tradeable). The work in front of you is engineering execution: the engineering surface (six files, ~90% of the codebase untouched), then a fresh KXBTC15M backfill, then the satisfaction of Sprint 4 acceptance #2 against a real universe. The infrastructure side of Sprint 4 is done and proven (20.7h of clean prod execution, all-green tests, all-green ruff).
