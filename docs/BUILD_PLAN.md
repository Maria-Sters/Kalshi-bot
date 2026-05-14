# PHANTOM COPY — Kalshi Build Plan

**Status:** Planning. No code written yet.
**Author:** Claude (drafted with pbot-6)
**Date:** 2026-05-14
**Repo:** `C:\Users\Tulu\projects\phantom-copy`
**Deploy target:** Hetzner Ashburn VPS (US-East)

---

## 0. Scope decisions (locked)

| Decision | Choice | Why |
|---|---|---|
| Whale layer | **Dropped** | Kalshi is a regulated CFTC exchange. No on-chain visibility, no public account leaderboard, no Goldsky equivalent. The PDF's "Whale Copy Agent" and `poly_data`-style pipeline cannot be ported. |
| Edge replacement | **Order book + external signals** | Convergence Agent (external: Binance/Coinbase/news) + Arbitrage Agent (mathematical: order book imbalance, spread, fair-value vs external) |
| Strategy focus | **Type 1 first, Type 2 in parallel** | Ship a window-open BTC strategy on public data while a tick recorder collects WS data for future Type 2 (market-making, ladders) backtests |
| Language stack | **Python-only async** | No Polygon chain, no EIP-712 signing. Kalshi auth is RSA-PSS over `timestamp+method+path` — trivial in Python `cryptography`. Rust adds weeks for marginal latency on a non-on-chain venue. |
| Execution model | **REST + WS hybrid** | WS for live order book / fills, REST for order placement (Kalshi pattern). |
| Initial market | **BTC hourly windows** | Highest WS tick density, public price reference (Binance/Coinbase BTC-USD), matches your proven Polymarket setup, daylight-savings-immune. |

---

## 1. What this is NOT (explicitly out of scope)

- No on-chain anything (no Polygon, no USDC, no smart contracts, no EIP-712, no `rs-clob-client`)
- No whale wallet tracking, no copy trading, no leaderboard scraping
- No web dashboard, no HTTP server (TUI only, per PDF security argument)
- No Polymarket trading from this codebase (your existing `@pbot-6` infra is separate)
- No multi-account / multi-key rotation in v1
- No options on Kalshi events (binary YES/NO only)

If we want any of these later, they're explicit Phase 10+ additions.

---

## 2. Architecture (Kalshi-adapted PHANTOM COPY)

```
┌─────────────────────────────────────────────────────────────┐
│  L6: Orchestration & Monitoring (Textual TUI)               │
│  ──────────────────────────────────────────────────────────│
│  L5: Execution Engine (Python async, REST place/cancel)    │
│  ──────────────────────────────────────────────────────────│
│  L4: Multi-Agent Consensus (Claude API)                     │
│      • Arbitrage Agent (math/order-book)                    │
│      • Convergence Agent (Binance/news/sentiment)           │
│      • [Whale Copy Agent DROPPED]                           │
│  ──────────────────────────────────────────────────────────│
│  L3: Market Filter / Scoring (lightweight Claude pass)      │
│  ──────────────────────────────────────────────────────────│
│  L2: Signal Layer (NEW — replaces whale layer)              │
│      • Order book imbalance / aggression                    │
│      • Binance/Coinbase BTC-USD reference price feed        │
│      • Volume spike + spread shift detection                │
│  ──────────────────────────────────────────────────────────│
│  L1: Data Ingestion (your 6-layer WS hardened for Kalshi)  │
│      + parallel Type-2 tick recorder (DuckDB/Parquet)       │
└─────────────────────────────────────────────────────────────┘
```

### Key Kalshi-specific facts to bake in

- **Auth:** RSA-PSS-256 signature over `timestamp_ms + HTTP_METHOD + path` (no query string). Headers: `KALSHI-ACCESS-KEY`, `KALSHI-ACCESS-SIGNATURE`, `KALSHI-ACCESS-TIMESTAMP`.
- **API base:** `https://api.elections.kalshi.com/trade-api/v2` (prod) / `https://demo-api.kalshi.co/trade-api/v2` (demo for dry-run).
- **WS endpoint:** `wss://api.elections.kalshi.com/trade-api/ws/v2`. Same auth headers, plus subscribe message after connect.
- **WS channels we need:** `orderbook_delta`, `ticker_v2`, `trade`, `market_lifecycle_v2`, `fill` (private).
- **Hierarchy:** Series → Event → Market (ticker format like `KXBTC-26MAY14H17-T100000` = BTC, May 14 2026 17:00, threshold $100k).
- **Pricing:** integer cents 1–99 (NOT $0.01–$0.99 floats — store as int, present as cent string).
- **Historical cutoff:** rolling ~3 months. Pre-cutoff queries must use historical endpoints (`/historical/trades` etc.). Router needs to switch automatically.
- **Rate limits:** ~10 req/s standard, 50 req/s for advanced tier. Build with token-bucket rate limiter from day 1.
- **Fees:** Kalshi charges per-contract fees that vary by price (highest near 50¢). Bake into all PnL calcs — your "+5¢ to break even, +10¢ to profit" rule needs Kalshi-fee re-derivation per market.

---

## 3. Tech stack

| Layer | Pick | Why |
|---|---|---|
| Runtime | Python 3.12 | Mature async, fast cryptography, matches your Polymarket workflow |
| HTTP | `httpx[http2]` | HTTP/2 multiplexing, connection pooling, async-native |
| WebSocket | `websockets` 12+ | Battle-tested, ping/pong handling |
| Auth | `cryptography` | RSA-PSS-256 signing |
| Tick storage | DuckDB + Parquet | Columnar, zero-config, ideal for backtest queries |
| State | SQLite (positions/orders) | Single-writer, crash-safe, easy to inspect |
| Config | `pydantic-settings` + `.env` | Typed config, no hardcoded values |
| Logging | `structlog` JSON | Machine-parseable for post-mortem |
| TUI | `textual` | Already in PDF; Python-native; rich widgets |
| LLM | `anthropic` SDK + structured outputs | `output_format: json_schema`, hard schema enforcement |
| Process mgmt | `systemd` units on VPS | Auto-restart, journald logging |
| Backtest | numpy + numba (hot loops) | Vectorized; numba JIT only where measurement proves need |
| Secrets | `pass` (Unix) or `.env` + chmod 600 | Phantom-secrets MCP optional later; not blocking for v1 |

**No:** Rust (yet), Redis (overkill for single-node), Postgres (DuckDB+SQLite are enough), Docker (systemd is simpler and lower-latency).

---

## 4. Repo layout

```
phantom-copy/
├── README.md
├── pyproject.toml              # uv-managed, Python 3.12+
├── .env.example
├── .gitignore
├── docs/
│   ├── BUILD_PLAN.md           # this file
│   ├── KALSHI_API_NOTES.md     # endpoint reference + gotchas
│   ├── RISK_CONTROLS.md        # kill switches, position limits
│   └── POSTMORTEMS/            # one .md per incident
├── src/phantom/
│   ├── __init__.py
│   ├── config.py               # pydantic-settings
│   ├── auth.py                 # RSA-PSS signer
│   ├── kalshi/
│   │   ├── rest.py             # REST client (async, rate-limited)
│   │   ├── ws.py               # WS client (one connection)
│   │   ├── ws_pool.py          # 6-layer hardened pool
│   │   ├── historical.py       # auto-routing pre/post cutoff
│   │   ├── models.py           # pydantic types for API responses
│   │   └── tickers.py          # parse KXBTC-26MAY14H17-T100000 etc.
│   ├── data/
│   │   ├── recorder.py         # Parquet tick recorder (Type 2 prep)
│   │   ├── backfill.py         # historical → DuckDB
│   │   └── store.py            # DuckDB query helpers
│   ├── signals/
│   │   ├── orderbook.py        # imbalance, microprice, aggression
│   │   ├── external.py         # Binance/Coinbase reference feed
│   │   └── reference.py        # fair-value computation
│   ├── filter/
│   │   └── market_filter.py    # Claude lightweight pass (L3)
│   ├── agents/
│   │   ├── arbitrage.py        # math agent
│   │   ├── convergence.py      # external/news agent
│   │   ├── consensus.py        # 2/2 voting (we have 2, not 3)
│   │   └── prompts/
│   │       ├── arbitrage.md
│   │       └── convergence.md
│   ├── strategy/
│   │   ├── base.py             # strategy template (your Step 5 spec)
│   │   ├── type1_btc_open.py   # window-open BTC entry
│   │   └── exits.py            # staged limit exits + stops
│   ├── execution/
│   │   ├── engine.py           # order lifecycle, NSF handling
│   │   ├── risk.py             # kill switches, position caps
│   │   └── orders.py           # place/cancel/replace
│   ├── backtest/
│   │   ├── harness.py          # event-driven replay
│   │   ├── sweep.py            # multivariate + 3-fold CV
│   │   └── fees.py             # Kalshi fee model
│   ├── tui/
│   │   ├── app.py              # Textual app
│   │   ├── equity.py
│   │   ├── consensus_log.py
│   │   └── orderbook.py
│   ├── orchestrator.py         # main asyncio entrypoint
│   └── kill.py                 # emergency cancel-all script
├── tests/
│   ├── test_auth.py
│   ├── test_tickers.py
│   ├── test_ws_pool_layers.py
│   ├── test_risk.py
│   └── test_backtest_match.py  # 3% live-vs-backtest tolerance
├── scripts/
│   ├── dry_run_live.py         # zero-balance live simulation
│   ├── record_only.py          # Type 2 data collector (long-running)
│   └── replay.py               # backtest a recorded session
└── deploy/
    ├── systemd/
    │   ├── phantom.service
    │   ├── phantom-recorder.service
    │   └── phantom-tui.service
    └── README.md
```

---

## 5. Phase breakdown

Each phase has: deliverable, acceptance criteria, est. wall-clock time (assuming focused build sessions, not calendar days).

### Phase 0 — Scaffold & Auth (2-3 hours)
**Deliverable:** Can authenticate against Kalshi demo, place + cancel a 1¢ test order, receive a WS message.

- `pyproject.toml` with `uv`
- `src/phantom/config.py` reads `.env` (KALSHI_API_KEY_ID, KALSHI_PRIVATE_KEY_PATH, ANTHROPIC_API_KEY, env=demo|prod)
- `src/phantom/auth.py` RSA-PSS-256 signer with unit tests
- `src/phantom/kalshi/rest.py` minimal: `get_balance()`, `place_order()`, `cancel_order()`
- `src/phantom/kalshi/ws.py` single-connection subscribe to `orderbook_delta`, prints first 10 ticks
- `scripts/smoke.py` runs the above end-to-end against demo

**Acceptance:** smoke script prints `auth ok / balance: $X / placed order id=... / cancelled / received N ticks` against demo env.

---

### Phase 1 — Hardened 6-layer WS pool + tick recorder (3-5 days)
**Deliverable:** Production-grade WS ingestion matching your Polymarket playbook layers, plus a parallel recorder writing Parquet for future Type 2 backtests.

Implement each layer with a unit test:

1. **Warmup & Quality Gate** — 15s pre-window connection, 5s gate: ≥3 ticks per market, no >5¢ jumps, else skip window.
2. **Dynamic Spawning** — N=100 (config) parallel WS connections. Every 4s kill+respawn slowest 10%. First unique tick wins.
3. **Stale Tick Guard** — Reject ticks where delta from warmup baseline >15¢. Log `STALE_REJECT`.
4. **First-Tick Skip** — Drop the first tick from any new connection.
5. **Staggered Startup** — Spread N connections evenly over 1000ms.
6. **Anti-Jitter Reaper** — Per-connection jitter EMA, cull worst first, 8s grace, max 20 respawns/min, max 2/cycle. Culled replicas lose tracking data.

**Parallel recorder** runs as separate asyncio task — every accepted tick → Parquet partitioned by `date=/market=`. Append-only, no compaction in v1. This is your Type 2 dataset starting to grow from day 1.

**Acceptance:**
- Unit test for each layer (mock WS feeds with synthetic stale/jitter behavior)
- Integration test: 1-hour run on demo, observe respawn metrics, verify no duplicate accepted ticks, verify Parquet integrity
- `pyarrow` can read back the day's parquet, count matches in-memory accept counter

---

### Phase 2 — Historical routing + backfill (2-3 days)
**Deliverable:** Single API surface `get_trades(market, start, end)` that transparently routes pre/post Kalshi's rolling cutoff.

- `src/phantom/kalshi/historical.py` — checks `start` against current cutoff (cutoff = now − 90 days, but read from Kalshi's own metadata if exposed), routes accordingly
- `src/phantom/data/backfill.py` — pulls 18 months of BTC hourly windows into DuckDB, dedupes, normalizes
- Verify against a few known windows manually

**Acceptance:** `python -m phantom.data.backfill --series KXBTC --months 18` populates DuckDB; row count matches Kalshi's own market stats within 0.1%.

---

### Phase 3 — Type 1 strategy + backtest harness (3-5 days)
**Deliverable:** Working BTC window-open strategy with sweep + cross-validation + your 3% live-match rule.

- `src/phantom/strategy/base.py` — strategy interface: `should_enter(window_state) -> Decision | None`, `should_exit(position, market_state) -> ExitAction | None`
- `src/phantom/strategy/type1_btc_open.py` — entry at window open based on Binance BTC-USD direction (1m, 5m, 15m) + mean reversion. Encodes your "win rate vs entry price" math: entry threshold derived from required-WR + Kalshi fees.
- `src/phantom/backtest/harness.py` — event-driven replay over DuckDB
- `src/phantom/backtest/sweep.py` — multivariate parameter sweep + 3-fold time-series CV + overfitting guard (out-of-sample degradation threshold)
- `src/phantom/backtest/fees.py` — Kalshi fee curve (price-dependent), settlement vs early-exit fee handling
- Tests:
  - `test_backtest_match.py` — replay a recorded live session, assert backtest PnL within 3% of live PnL

**Acceptance:** Backtest produces a config with WR + ROI + entry-price distribution, all by US/Asian hour and weekday/weekend cohorts. Out-of-sample test set degrades <20% from in-sample (anything more = overfit, reject).

---

### Phase 4 — Multi-agent consensus (3-4 days)
**Deliverable:** Two Claude agents (Arbitrage + Convergence) vote on every signal pre-execution. Disagreement → reject.

- `src/phantom/agents/arbitrage.py` — system prompt focuses on mathematical mispricing vs external (Binance) and order-book microstructure
- `src/phantom/agents/convergence.py` — focuses on news/sentiment (initial v1: just Binance price delta + macro economic calendar; news ingestion is Phase 8+)
- Both use Anthropic structured outputs (`output_format: {type: "json_schema", schema: ...}`) — required keys: `market_id`, `signal: "enter" | "skip"`, `direction: "yes" | "no"`, `confidence: 0-1`, `reasoning_summary`, `flags: []`
- `src/phantom/agents/consensus.py` — 2/2 unanimous = full Kelly-sized position, 1/2 = skip (we don't have 3 agents so no half-size tier), 0/2 = skip
- Token budget: cap at 500 input + 200 output per agent per decision (cost ~$0.01/decision at Sonnet 4.6 pricing → $50/month at 10 trades/day)
- Add `CLAUDE.md` master operating manual in repo root — global risk limits, forbidden actions, circuit breakers

**Acceptance:**
- Synthetic test: feed each agent 20 historical setups with known outcomes, measure agreement rate and PnL of consensus filter vs no filter
- Hallucination test: feed malformed market data, agents must flag and skip (not invent reasoning)

---

### Phase 5 — Execution engine + risk controls (3-5 days)
**Deliverable:** Place orders with strict spread tolerance, position caps, and a working kill switch.

- `src/phantom/execution/orders.py` — typed order lifecycle, idempotency keys, partial-fill handling
- `src/phantom/execution/engine.py` — limit-only by default (no market orders, per PDF slippage section), spread tolerance check before submit
- `src/phantom/execution/risk.py`:
  - Max daily loss → halt + cancel-all + page operator
  - Max position size per market (% of equity)
  - Max concurrent positions
  - Max entry price (your "never above 85¢" BTC rule, configurable per series)
  - Stale-quote rejection (>2s old WS data → reject submit)
  - NSF errors are caught, logged as data, and fed back to backtest dataset
- `src/phantom/kill.py` — standalone script, cancels every open order, closes WS, exits. Bound to a hotkey in the TUI.
- Exits (`src/phantom/strategy/exits.py`):
  - Staged limit orders at modeled-shift targets (PDF's $0.40→$0.70 example, scale out at $0.60)
  - Stop loss optional per strategy (your playbook notes sometimes no-stop performs better on short windows — make it configurable)
  - Hard time-to-resolution exit (don't hold to settlement)

**Acceptance:**
- Risk unit tests cover every limit (try to violate each, must be rejected)
- Kill switch test: spawn fake open orders in demo, run `phantom.kill`, verify all cancelled within 2s

---

### Phase 6 — Dry-run live (1-7 days, per playbook)
**Deliverable:** Run on real account, zero balance. Capture every error (especially NSF), feed errors back into backtest dataset, iterate until backtest matches live within 3%.

- `scripts/dry_run_live.py` — runs full stack against prod API with $0 balance; all order submits will fail with NSF or similar; log every attempt as if filled
- Replay logged "would-have-traded" sequence through backtest; compare distributions

**Acceptance:** Backtest PnL vs live "would-have" PnL match within ±3% over a ≥48h window. If not, find the divergence, fix, repeat.

---

### Phase 7 — TUI dashboard (2-3 days)
**Deliverable:** Textual app running in tmux/screen on the VPS with telemetry per PDF spec.

Widgets:
- Live equity curve (USD balance + open-position mark-to-market)
- Order book panel (current focused market)
- Consensus log (last 50 agent decisions with JSON-parsed verdicts)
- WS pool health matrix (per-connection jitter EMA, respawns/min, accept rate)
- Category heatmap (capital allocation by series)
- Hotkeys: `q` quit, `K` kill switch (with double-confirm), `p` pause new entries

**Acceptance:** Boots in <2s, renders cleanly on 80x24 SSH, no exception traces on disconnect.

---

### Phase 8 — Type 2 prep (ongoing from Phase 1)
**Deliverable:** A growing Parquet dataset and at least one Type 2 strategy hypothesis ready to backtest once data depth is sufficient.

The recorder from Phase 1 has been running. Once we have ≥30 days of BTC tick data:
- First Type 2 candidate: passive limit ladder (5 levels each side) with cancel-on-quote-shift logic
- Backtest it through the harness with realistic fill modeling

**Acceptance:** ≥1 viable Type 2 setup with >3% backtest-vs-live match, ready for dry-run.

---

### Phase 9 — Small-size live deploy
**Deliverable:** Real money, smallest possible size, monitored.

- Start with $500 account, max $50 per position
- Monitor daily for 1 week, then scale conservatively
- Watch for fishy resolutions (1¢ flips vs Binance/Coinbase chart) — log + pause affected series

---

## 6. Hard rules (operate or die)

These are non-negotiable from your playbook + PDF. Code them as assertions, not comments.

1. **No market orders.** Limit-only with spread tolerance. Exception requires a written override commit message.
2. **Backtest must match live within 3%** before any size increase.
3. **Treat NSF / API errors as signal data**, not noise. Replay them through backtest.
4. **One idea per 1–7 days.** No parallel strategy development on the same market.
5. **Never deploy if testnet/prod flags are inconsistent.** Circuit-breaker check on startup.
6. **Kill switch must work without the TUI** (`python -m phantom.kill` from any SSH session).
7. **No hardcoded secrets, ever.** `.env` + chmod 600 minimum; phantom-secrets MCP later.
8. **Daily journal entry** in `docs/JOURNAL/YYYY-MM-DD.md`: PnL, WR, anomalies, decisions.
9. **Cross-verify resolutions** vs Binance + Coinbase before holding to settlement. >1¢ mismatch → pause series.
10. **Fishy whale dumps don't apply to us anymore** (no copy trading), but watch for sudden volume + spread spikes that suggest exchange-side issues.

---

## 7. Cost model

| Item | Monthly |
|---|---|
| Hetzner VPS (Ashburn, CCX13: 2 vCPU, 8GB, dedicated) | ~$13 |
| Anthropic API (Sonnet 4.6, ~10 decisions/day × 2 agents × $0.01) | ~$10 |
| External data (Binance/Coinbase public WS — free) | $0 |
| Domain/secrets management | $0–5 |
| **Total** | **~$25-30** |

Matches PDF's stated $25/mo target.

---

## 8. Risks specific to Kalshi vs Polymarket

| Risk | Mitigation |
|---|---|
| Regulated venue — KYC/account locks | Stay within ToS; document every automated action; have a manual fallback. |
| No public PnL leaderboard = harder to find edge sources | Replaced with order book microstructure + external reference (this plan). |
| Fees are higher than Polymarket and price-dependent | Bake into `backtest/fees.py` from day 1; entry threshold math accounts for fees. |
| Lower liquidity in non-flagship markets | Stick to BTC + maybe 2-3 high-volume series in v1. |
| WS auth more complex than Polymarket (RSA-PSS not EIP-712) | Unit-test signer extensively in Phase 0. |
| Historical 3-month cutoff | Auto-routing in Phase 2. |
| Possible IP-blocking from VPS region | Verify Hetzner Ashburn isn't on Kalshi's blocklist during Phase 0; have residential-proxy fallback documented. |
| Kalshi can change market mechanics (e.g., switch winner-takes-all rules) | Monitor `market_lifecycle_v2` channel; halt on schema changes. |

---

## 9. Open questions to resolve before Phase 0

1. **Demo vs prod account:** Do you have Kalshi API keys yet? Demo (`demo-api.kalshi.co`) vs prod (`api.elections.kalshi.com`) — Phase 0 must hit demo first.
2. **VPS provisioned?** Ashburn box ready, or still to spin up? Phase 6 needs it live.
3. **Initial bankroll for Phase 9:** Confirm $500 starting size or different.
4. **TUI deployment target:** Run TUI locally over SSH to VPS, or run TUI on VPS via tmux/mosh?
5. **Git host:** Local-only, or push to private GitHub for backup? (Strong recommend: private GitHub from day 1 for crash recovery.)

---

## 10. Estimated total wall-clock to first live $50 trade

- Phase 0: 0.5 day
- Phase 1: 4 days
- Phase 2: 2 days
- Phase 3: 4 days
- Phase 4: 3 days
- Phase 5: 4 days
- Phase 6: 3 days (minimum dry-run window)
- Phase 7: 2 days
- Phase 9: same day as Phase 6 acceptance

**Aggressive estimate: ~22 working days (4-5 weeks).**
**Realistic with iteration on Phase 3 strategy tuning: 6-8 weeks.**

This is the discipline your playbook demands. Each "1-7 days per idea" cycle applies inside Phase 3.

---

## 11. Next action when you approve

I will start Phase 0 by:
1. Creating `pyproject.toml`, `.gitignore`, `README.md`, `.env.example`
2. Writing `src/phantom/config.py` and `src/phantom/auth.py` with unit tests
3. Writing `src/phantom/kalshi/rest.py` minimal client
4. Writing `src/phantom/kalshi/ws.py` minimal client
5. Writing `scripts/smoke.py`
6. Confirming it works against `demo-api.kalshi.co` with your test keys

I will not write Phase 1+ code until Phase 0 smoke passes end-to-end.

---

*Reviewers should challenge anything in §6 (hard rules) or §1 (scope). Everything else is implementation detail and changeable.*
