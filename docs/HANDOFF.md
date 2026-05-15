# Handoff — Resume mid-Sprint 4

**Last touched:** 2026-05-15 (Sprint 4 Days 1-2, 3, 4, 6, 6.5, 7a, 7c, 7c-wired, 9 + Sprint 1 backlog FULLY CLEARED)
**Last commit:** `d53b447` — `feat(pool): Sprint 1 backlog — offline ParquetRecorder compaction`
**Branch state:** 26+ commits ahead of `origin/main` (this commit makes it 27; includes Sprints 2, 3, all of Sprint 4 a-doable, the full Sprint 1 backlog clear, and this doc commit)
**Tests:** 797 passing, ruff clean
**Background task `b4ac9nv5m`:** **FAILED** with `httpx.RemoteProtocolError: ConnectionTerminated error_code:0, last_stream_id:39999` AFTER the hotfix's enumeration ran successfully but the trade-fetch phase hit one HTTP/2 connection bug + one config gotcha (running against demo env, which has no real trade volume). HTTP/2 fix shipped in `c3e1501`; env flip is still operator-driven. See "Backfill failure post-mortem" below.

---

## TL;DR — what to do first

1. **Flip `PHANTOM_ENV=prod` in `.env` and re-run the backfill.** This is the only AI-doable Day 7 task remaining (it's operator-driven because of the real-money implications). HTTP/2 reconnect shipped in `c3e1501`, so a long-running backfill can now survive past Kalshi's ~20K-request GoAway. The 0-trades result from `b4ac9nv5m` was rooted in the demo environment (verified: demo `/markets/trades` returns valid `{cursor, trades: []}` for both T- and B-prefix tickers — endpoint and routing both work; demo just has no real volume). Before re-running, clear the 176 stale `backfill_progress` rows (see "Cleanup before retrying backfill" below).

2. **(Optional) Populate the TLS pin bundle** to enable Day 9 H3 enforcement in prod. The mechanism is shipped (`8cb5b2c`); the bundle file is operator-provisioned:
   ```powershell
   # 1) extract Kalshi's cert chain
   openssl s_client -connect api.elections.kalshi.com:443 -showcerts < /dev/null
   # 2) concatenate the chain into data/certs/kalshi.pem
   # 3) add to .env:
   #    PHANTOM_KALSHI_TLS_CA_BUNDLE=data/certs/kalshi.pem
   ```
   Without this, TLS verification still works (OS trust store); with it, MITM via a different CA fails the handshake.

3. **Days 5/8/10 stay blocked** on a successful backfill landing real trade volume. After `(1)` above lands prod data, Day 8's real-Kalshi sweep becomes the next big work item, Day 10 closes the sprint with retro + tag.

---

## Kickoff prompt for the next session

Copy and paste verbatim:

```
I'm resuming work on the PHANTOM COPY Kalshi trading bot at
C:\Users\Tulu\projects\phantom-copy. Sprint 4 is mostly shipped on
the code side: Days 1-2, 3, 4, 6, 6.5, 7a (HTTP/2 reconnect),
7c (risk validator enforcement), 7c-wired (validator threaded
through run_backtest), and 9 (PEM zeroization + TLS cert pinning)
are all committed. 23 commits ahead of origin/main, 787 tests,
ruff clean.

Remaining work is operator + data:
  - 7b: PHANTOM_ENV=demo→prod + backfill retry. The HTTP/2
    reconnect in c3e1501 lets long-running backfills survive
    Kalshi's GoAway at ~20K requests.
  - Optional H3 cert pin: populate data/certs/kalshi.pem via
    `openssl s_client` against api.elections.kalshi.com:443,
    then set PHANTOM_KALSHI_TLS_CA_BUNDLE in .env.
  - Days 5, 8, 10 remain blocked on the backfill landing real
    trade volume.

Read docs/HANDOFF.md and the latest journal entry
(docs/JOURNAL/2026-06-14-day6.md) for full state. Then:

  1. Run `uv run pytest -q` to confirm 787 tests still pass.
  2. Run `uv run ruff check src tests scripts` to confirm clean.
  3. Clean stale DuckDB state before retrying the backfill:
     `rm data/kxbtc.duckdb data/kxbtc.duckdb.wal data/kxbtc-backfill.log`
     (176 backfill_progress rows from the failed b4ac9nv5m run would
     otherwise cause the retry to skip those tickers as "done").
  4. Flip PHANTOM_ENV=prod in .env and re-run
     scripts/backfill_kxbtc.py --months 3 --series KXBTC --db
     data/kxbtc.duckdb. Monitor data/kxbtc-backfill.log for the
     first trades_inserted > 0 event (confirms prod data flowing).
  5. When the backfill lands, Day 8 (real-Kalshi sweep +
     reconciliation vs Sprint 3 hybrid) is the next big work
     item, followed by Day 10 (notebook + retro + sprint-4-complete
     tag).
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
| 5 | Mid-sprint check on real Kalshi data | ⏸ deferred (blocked on backfill) | — |
| 6 | `pool.py` ↔ strategy event-stream adapter | ✅ done | `f3dd3b0` |
| 6.5 | Fast market enumeration hotfix (visibility + filter + T-prefix) | ✅ done | `916456c` |
| 7 | HTTP/2 reconnect + risk validator (enforcement + wiring) | ✅ (a)+(c)+(c+) done; (b) env flip operator-driven | `c3e1501`, `ac1395b`, `bf9e668` |
| 8 | Real-Kalshi sweep + reconciliation vs Sprint 3 hybrid | ⏸ blocked on data | — |
| 9 | Sprint 1 backlog clear (PEM zeroization + TLS pinning); ladder stretch | ✅ M1+H3 shipped; ladder stretch blocked on Day 8 data | `2e01863`, `8cb5b2c` |
| 10 | Strategy notebook + Sprint 4 retro + tag | ⏸ blocked on Day 8 | — |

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
| 2 | Real-Kalshi sweep produces a winner clearing both gates | Day 8, blocked on data |
| 3 | Reconciliation between hybrid and real-Kalshi documented | Day 10, blocked on Day 8 |
| 4 | Live pool ↔ strategy adapter passes 1-hour acceptance run | Day 6 code done; live run is operator step |
| 5 | Risk validator rejects synthetic test case + emits right NoOp | ✅ done (`ac1395b` + `bf9e668`) |
| 6 | PEM zeroization + TLS pinning shipped + tested | ✅ done (`2e01863` + `8cb5b2c`) |
| 7 | 8-scenario regression stays 8/8 | ✅ (re-verified by midcheck on hybrid) |
| 8 | Sprint 2 + Sprint 3 tests all stay green | ✅ 787 passing |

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

- **Day 7 is done except (b):** (a) HTTP/2 reconnect (`c3e1501`), (c) risk validator enforcement (`ac1395b`), and (c+) validator wired into `run_backtest` (`bf9e668`) all committed. (b) `PHANTOM_ENV=prod` in `.env` + backfill retry remains operator-driven (real-money implication).
- **Day 9 (M1+H3) shipped:** PEM zeroization (`2e01863`) + TLS cert pinning mechanism (`8cb5b2c`). H3 has an operator-provisioning step (extract Kalshi's cert chain into a PEM bundle and point `PHANTOM_KALSHI_TLS_CA_BUNDLE` at it); without that step, TLS still works via OS trust store but no pinning is in effect.
- **Sprint 1 backlog FULLY cleared:** the four items deferred from Phase 0 audits / Sprint 1 are all now shipped — M1 PEM zeroization (`2e01863`), H3 TLS pinning (`8cb5b2c`), received_at_ms on AcceptedTick (`431b7e6`), and offline recorder compaction (`d53b447` + `scripts/compact_recorder.py`). All four had "must clear before Sprint 5 launch" status; that pre-launch gate is now satisfied.
- **Day 5 + Day 8 + Day 10 are still blocked** on the backfill landing real trade data, which requires the (b) env flip above.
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
uv run pytest -q               # → 797 passed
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

That's it. The next session has everything it needs. Start with the kickoff prompt above; clean the stale DuckDB state; flip `PHANTOM_ENV=prod` and retry the backfill (the HTTP/2 reconnect will keep it running past Kalshi's GoAway). Optionally populate `data/certs/kalshi.pem` and set `PHANTOM_KALSHI_TLS_CA_BUNDLE` to activate the Day 9 H3 cert pin. When the backfill lands, Day 8 (real-Kalshi sweep + reconciliation vs Sprint 3 hybrid) is the next big work item, then Day 10 closes the sprint with retro + tag.
