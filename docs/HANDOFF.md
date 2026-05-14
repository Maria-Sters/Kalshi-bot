# Handoff — Resume after context-window exhaustion

**Last touched:** Sprint 2 Day 8 complete (2026-05-26)
**Last commit:** [`93f7577`](https://github.com/Maria-Sters/Kalshi-bot/commit/93f7577) on `main`
**Tests:** 562 passing, ruff clean

---

## TL;DR — pick up exactly here

You are mid-Sprint-2. Days 1-8 are shipped. **Day 9 (cohort analysis) is next**, then Day 10 (strategy notebook + retro) closes Sprint 2. Sprint 3 then starts on staggered exit ladders + real-data DuckDB loader.

To resume in a fresh Claude Code session:
1. **Paste the kickoff prompt below** to brief the new session.
2. New session reads this `HANDOFF.md` + `docs/JOURNAL/2026-05-26-day8.md` to load full context.
3. New session runs `uv run pytest -q` to confirm 562 tests still pass.
4. New session begins Day 9.

---

## Kickoff prompt for the next session

Copy and paste this verbatim into the new session:

```
I'm resuming work on the PHANTOM COPY Kalshi trading bot at
C:\Users\Tulu\projects\phantom-copy. The previous session ran out of
context. Read docs/HANDOFF.md and the latest journal entry
(docs/JOURNAL/2026-05-26-day8.md) for full state, then start Sprint 2
Day 9: cohort analysis.

Sprint 2 Day 9 deliverables (from docs/SPRINTS/sprint-2.md):
- Slice sweep results by hour-of-day (UTC) and weekday/weekend
- Surface regime sensitivity (playbook: "performance varies
  dramatically by time of day")
- CLI inspection tool

Last good commit on main: 93f7577. 562 tests passing. Run
`uv run pytest -q` first to confirm baseline. Then proceed to Day 9.
```

---

## Where we are — full Sprint 2 burn-down

```
Day 1-2 ✅  Strategy interface + breakeven math + signals Protocol + risk stub + contract test
Day 3   ✅  Binance + Coinbase WS clients (concrete ExternalPriceSource)
Day 4   ✅  Type 1 BTC window-open strategy with 4 entry gates
Day 5   ✅  Mid-sprint check — 8/8 scenarios pass
Day 6-7 ✅  Backtest harness + fill simulator + Kalshi fee model
Day 8   ✅  Parameter sweep + chronological CV + OOS-degradation guard
            └── Synthetic demo: 63% win rate, +3.62c mean PnL/trade on
                held-out test, OOS check PASS
Day 9   ⏳  Cohort analysis (hour-of-day, weekday/weekend) — NEXT
Day 10  ⏳  Strategy notebook + Sprint 2 retro
```

After Sprint 2 closes:
- Sprint 3: real-data DuckDB loader, staggered exit ladders, full pool integration
- Sprint 4: dry-run on demo with real account
- Sprint 5: $50 live launch

---

## Files to read first (next session)

In order of importance:

| File | Why |
|---|---|
| `docs/HANDOFF.md` (this file) | Resume context |
| `docs/JOURNAL/2026-05-26-day8.md` | Most recent context — what just shipped |
| `docs/SPRINTS/sprint-2.md` | Sprint plan with day-by-day deliverables |
| `docs/strategies/type1_btc_open.md` | Strategy preview (Day 5; fills out Day 10) |
| `docs/BUILD_PLAN.md` | Architecture and 9-phase roadmap |
| `docs/RETROS/sprint-1.md` | Sprint 1 retro for context on what came before |

---

## Repository state

### Layout

```
src/phantom/
├── auth.py                  # RSA-PSS Kalshi signer
├── clock.py                 # NTP drift check
├── config.py                # pydantic-settings
├── logging.py               # structlog config
├── kalshi/                  # REST + WS + Pool (Sprint 1)
│   ├── rest.py
│   ├── ws.py
│   ├── discovery.py         # runtime ticker discovery
│   ├── historical.py        # 90-day cutoff routing
│   └── pool/                # 6-layer WS pool (Sprint 1)
├── signals/                 # Protocols only (contract-test safe)
│   ├── external.py          # ExternalPriceSource Protocol, FakeExternalSource
│   └── consensus.py         # ConsensusExternalSource wrapper
├── sources/                 # Concrete WS clients (asyncio-coupled)
│   ├── binance.py           # BinanceTickerStream
│   └── coinbase.py          # CoinbaseTickerStream
├── strategy/                # Backtest=live; contract test forbids asyncio/kalshi imports
│   ├── events.py            # WindowOpen | Tick | Fill | OrderRejected | WindowClose
│   ├── actions.py           # EnterLimit | CancelOrder | ReplaceOrder | NoOp
│   ├── view.py              # MarketView, ExternalSnapshot, PositionView
│   ├── breakeven.py         # required_win_rate, expected_value, kelly_fraction
│   ├── base.py              # Strategy Protocol + StrategyReport + SkipReason
│   ├── tickers.py           # parse_btc_threshold
│   ├── type1_btc_open.py    # Type 1 BTC window-open strategy
│   └── scenarios.py         # 8-scenario regression suite + run_suite
├── execution/
│   ├── risk_validator.py    # Pass-through stub; enforces by Sprint 5
│   └── fee_model.py         # KalshiFeeModel (7c * P * (1-P) cents/contract)
└── backtest/
    ├── fills.py             # FillSimulator
    ├── harness.py           # BacktestWindow, run_backtest, TradeRecord
    ├── synthetic.py         # generate_synthetic_windows
    └── sweep.py             # SweepConfig, time_series_split, OOS guard, run_full_pipeline

scripts/
├── smoke.py                          # Sprint 0 demo smoke
├── live_pool_integration.py          # Sprint 1 1-hour live test
├── backfill_kxbtc.py                 # Sprint 1 historical backfill (orchestration only)
├── dry_strategy.py                   # Sprint 2 Day 5 scenario CLI
└── sweep_type1.py                    # Sprint 2 Day 8 sweep CLI

tests/                                # 562 tests
├── fixtures/
│   ├── ws_streams.py                 # Kalshi WS payload generators
│   ├── fake_ws.py                    # FakeWS for Pool tests
│   └── fake_pricing_ws.py            # FakeWS for source tests
└── test_*.py                         # 25+ test modules

docs/
├── BUILD_PLAN.md                     # Architecture
├── SPRINT_PLAN.docx                  # 6-sprint master plan
├── SPRINTS/sprint-1.md, sprint-2.md  # Per-sprint plans
├── RETROS/sprint-1.md                # Sprint 1 retro
├── JOURNAL/                          # ~15 daily entries
├── strategies/type1_btc_open.md      # Day 5 preview; finalized Day 10
└── HANDOFF.md                        # This file
```

### Dependencies

`pyproject.toml` declares: `httpx[http2]`, `websockets`, `cryptography`, `pydantic-settings`, `structlog`, `orjson`, `pyarrow`, `duckdb`. Dev: `pytest`, `pytest-asyncio`, `ruff`.

Python 3.12 via `uv` at `C:\Users\Tulu\.local\bin\uv.exe`.

---

## Day 9 specific deliverables (from sprint-2.md)

**Goal:** Slice sweep results by time-of-day to surface regime sensitivity. Playbook quote: *"Always test entries at window open and 60 seconds in. Factor in US vs Asian hours, weekdays vs weekends, and work-hour effects — performance varies dramatically by time of day."*

Build:

1. `src/phantom/backtest/cohorts.py` — cohort splitter:
   - `Cohort` dataclass: `(name, predicate, results)`
   - `split_by_hour_of_day(results: tuple[SweepResult, ...], windows: tuple[BacktestWindow, ...])` → grouped results per UTC hour
   - `split_by_weekday_weekend(results, windows)` → 2-cohort split
   - `split_by_session(results, windows)` → US / Asian / Europe heuristic split
   - Each split returns `tuple[Cohort, ...]` with per-cohort PnL/win-rate/trades

2. `scripts/cohort_type1.py` — CLI:
   - Generate synthetic windows
   - Run the winning Day 8 config against them
   - Slice trades by cohort
   - Print PnL/win-rate/Sharpe per cohort
   - Highlight cohorts where PnL is negative (candidates for time-of-day skip filter)

3. Tests: `tests/test_backtest_cohorts.py`:
   - Cohort splitter correctness (right trades land in right buckets)
   - Aggregate stats per cohort (mean PnL, win rate, count)
   - Empty cohorts handled (zero trades → PnL=0, win_rate=0)
   - Weekday/weekend boundary cases (midnight crossings)

Acceptance: cohort report shows hour-of-day and weekday/weekend breakdowns per Sprint 2 §5.3 acceptance criterion 4.

---

## Day 10 specific deliverables

Goal: finalize Sprint 2.

1. **`docs/strategies/type1_btc_open.md`** — full strategy notebook
   - Replace Day 5's preview with actual sweep results
   - Include cohort findings from Day 9
   - Document chosen production config
   - Note what real-data sweep would tell us

2. **`docs/RETROS/sprint-2.md`** — Sprint 2 retro
   - Same shape as `docs/RETROS/sprint-1.md`
   - Metrics: tests count delta (282 → 562 = +280)
   - What shipped, what surprised, what deferred
   - Sprint 3 preview (real-data loader, staggered exits, integration with live pool)

3. **Tag** `sprint-2-complete`

---

## Verify state command sequence

In the new session, run these to confirm baseline:

```powershell
cd C:\Users\Tulu\projects\phantom-copy
$env:PATH = "C:\Users\Tulu\.local\bin;$env:PATH"

# Confirm test baseline
uv run pytest -q
# Expected: 562 passed

# Confirm lint clean
uv run ruff check src tests scripts
# Expected: All checks passed!

# Confirm sweep CLI still works
uv run python scripts/dry_strategy.py
# Expected: 8/8 scenarios pass

# Confirm git is on the right commit
git log --oneline -5
# Top should be: 93f7577 feat(backtest): Sprint 2 Day 8 — parameter sweep + CV + OOS-degradation guard
```

If any of these fail, **stop and investigate** before starting Day 9.

---

## Key invariants — do not break

1. **Contract test (`tests/test_strategy_no_forbidden_imports.py`):** strategy/ and signals/ must not import asyncio/time/httpx/websockets/kalshi.*/clock. This is what makes backtest == live. If you add anything to either package that needs runtime coupling, put it in `src/phantom/sources/` instead.

2. **8-scenario regression suite (`tests/test_type1_scenarios.py`):** Type 1's decision behavior is locked. If you change a gate, scenarios should still pass — if they intentionally shouldn't, update the suite WITH the change in the same commit.

3. **`Type1BtcWindowOpen` interface stability:** Sprint 2 Day 4 ships the strategy; sweep wires its 6 params through SweepConfig. Adding params is fine; renaming/removing requires updating SweepConfig too.

4. **`MarketView` shape stability:** the strategy depends on this. Adding fields is OK; removing/renaming breaks both the live pool integration (Sprint 1) and the backtest harness (Sprint 2).

5. **Demo-only smoke gate:** `scripts/smoke.py` and `scripts/live_pool_integration.py` refuse to run if `PHANTOM_ENV != demo` or URLs don't contain "demo". Don't bypass.

6. **No commits without user permission.** Past sessions established that the user runs the integration tests against live demo; you don't. Build and test locally; commit; push; report.

---

## Things deferred / open items

- **Real-data sweep** — synthetic only today. Sprint 3 priority. Requires either Sprint 1 recorder accumulating live data OR running `backfill_kxbtc.py` end-to-end (hours of API calls).
- **DuckDB / Parquet loader for BacktestWindow** — Sprint 3.
- **Staggered exit ladders** (playbook's $0.40 → $0.60/0.65/0.70 pattern) — Sprint 3.
- **B-prefix Kalshi market support** — Type 1 v1 only handles T-prefix thresholds. A separate strategy class for range markets when needed.
- **Live integration acceptance** — `scripts/live_pool_integration.py --duration 3600` against real demo creds hasn't been run by the user yet. Sprint 1 code-complete pending.
- **Pool dashboard via Textual TUI** — BUILD_PLAN §7. Today's `pool/dashboard.py` is a text-only stopgap.
- **Confidence model refinement** — Day 8 found `slope=20` works on synthetic data; real-data sweep may find a sigmoid curve is even better. Open until Sprint 3+.

---

## How to get help mid-session

If you (the next session) hit something unclear:

- Read the relevant journal entry first (`docs/JOURNAL/YYYY-MM-DD-*.md`).
- Read the relevant test file — they encode invariants better than comments.
- Use the `Backend Architect` subagent for design questions before implementing (proven pattern across Sprint 1 and Sprint 2).
- Use the `Code Reviewer` subagent before committing anything in a hot path (real money will eventually flow through this code).
- Use the `Explore` subagent for codebase questions ("where is X defined") rather than reading 50 files yourself.

---

## Commits since Sprint 0

Most recent first (run `git log --oneline` for current):

```
93f7577  Day 8 — sweep + CV + OOS guard
2922ab5  Day 6-7 — backtest harness
4d82c16  Day 5 — mid-sprint check
a8bd5a2  Day 4 — Type 1 strategy
cfc2469  Day 3 — Binance + Coinbase
0509173  Day 1-2 — interface + breakeven + signals
1e06408  Sprint 1 Day 10 — dashboard + live integration
c3fc382  Sprint 1 Day 8 — Parquet recorder
cf9f00a  Sprint 1 Day 9 — discovery + historical
4489da6  Sprint 1 Day 6-7 — Pool orchestrator
161b437  Sprint 1 Day 3-4 — L2 machinery
554a8e6  Sprint 1 Day 2 — structlog + secrets
53ae654  Sprint 1 Day 1 — L1/L4/L5
b51011e  Phase 0 corrections from live demo
55570ad  Phase 0 docs
7e4e2c0  Phase 0 client
b79e266  Project scaffold
```

Tag: `sprint-0-complete` on `b51011e` after demo smoke passed.

---

That's it. The next session has everything it needs. Start with the kickoff prompt above.
