# Sprint 2 — Strategy & Backtest

**Started:** 2026-05-21 (Day 1)
**Length:** 10 working days
**Goal:** Type 1 BTC window-open strategy backtested with proper fee model, parameter sweep, 3-fold CV, and OOS-degradation guard. Candidate config that survives a held-out month with statistical significance.

---

## Architecture (locked after Backend Architect review)

```
src/phantom/
├── strategy/                       # NEW (Sprint 2)
│   ├── __init__.py                 # Strategy Protocol, public types
│   ├── events.py                   # Event union: WindowOpen|Tick|Fill|OrderRejected|WindowClose
│   ├── actions.py                  # Action union: EnterLimit|CancelOrder|ReplaceOrder|NoOp
│   ├── view.py                     # MarketView frozen dataclass + PositionView
│   ├── breakeven.py                # required_win_rate, expected_value (pure math)
│   ├── base.py                     # Strategy Protocol — single on_event method
│   └── type1_btc_open.py           # Concrete Type 1 strategy (Day 3-4)
├── signals/                        # NEW (Sprint 2)
│   ├── __init__.py
│   ├── external.py                 # ExternalPriceSource Protocol, FakeExternalSource
│   ├── consensus.py                # ConsensusExternalSource (wraps Binance+Coinbase)
│   ├── binance.py                  # BinanceTickerStream (Day 3-4)
│   └── coinbase.py                 # CoinbaseTickerStream (Day 3-4)
├── execution/                      # NEW (Sprint 2)
│   ├── __init__.py
│   ├── risk_validator.py           # Pass-through stub today; enforces by Sprint 5
│   └── fee_model.py                # Kalshi per-contract fees (Day 6)
└── backtest/                       # NEW (Sprint 2)
    ├── harness.py                  # Event-driven replay (Day 6-7)
    ├── sweep.py                    # Parameter sweep + 3-fold CV (Day 8-9)
    └── cohorts.py                  # Hour-of-day, weekday/weekend splits (Day 9)
```

**Strategy = state machine.** The strategy class IS the state. The runner pushes events; the strategy returns actions. No globals, no implicit state.

**Backtest = live by construction.** Strategy module is forbidden from importing `asyncio`, `phantom.kalshi.rest`, `phantom.kalshi.pool`, `time`. A test walks the AST and fails on any violation. Same `MarketView` shape feeds both runners.

---

## Story backlog (10 stories)

| ID | Story | Est | Day | Status |
|---|---|---|---|---|
| S2-1 | Strategy interface (events, actions, view, Protocol) | 1d | 1-2 | in progress |
| S2-2 | External signal abstraction (Protocol + Fake + Consensus shell) | 0.5d | 1-2 | in progress |
| S2-3 | breakeven.py math + tests | 0.5d | 1 | in progress |
| S2-4 | RiskValidator stub | 0.25d | 2 | pending |
| S2-5 | Contract test: no forbidden imports in strategy/ | 0.25d | 2 | pending |
| S2-6 | Binance + Coinbase WS clients (concrete external sources) | 1d | 3 | pending |
| S2-7 | Type 1 strategy: window-open + mean reversion + entry math | 1.5d | 3-4 | pending |
| S2-8 | Backtest harness: event-driven replay over DuckDB ticks | 1.5d | 6-7 | pending |
| S2-9 | Kalshi fee model | 0.5d | 6 | pending |
| S2-10 | Parameter sweep + 3-fold time-series CV + OOS guard | 1d | 8 | pending |
| S2-11 | Cohort analysis (US/Asian hours, weekday/weekend) | 0.5d | 9 | pending |
| S2-12 | Strategy notebook in docs/strategies/type1_btc_open.md | 0.5d | 10 | pending |

---

## Day-by-day schedule

**Day 1-2 (this session):** Strategy/events/actions/view + breakeven math + signals abstraction + RiskValidator stub + contract test. ~65 new tests.
**Day 3:** Binance + Coinbase WS clients implementing `ExternalPriceSource`. ConsensusExternalSource integration tests.
**Day 4:** Type 1 strategy — window-open entry based on Binance 1m/5m/15m direction + mean reversion. Entry math gates: never above 85¢, required WR check.
**Day 5:** Mid-sprint check. Strategy must produce decisions on synthetic historical data.
**Day 6-7:** Backtest harness — event-driven replay over DuckDB. Fee model. Fills simulated against orderbook depth where available.
**Day 8:** Parameter sweep over entry thresholds, mean-reversion sensitivity, exit fractions. 3-fold time-series CV (train 12mo / val 3mo / test 3mo). OOS-degradation guard rejects configs where Sharpe drops >20%.
**Day 9:** Cohort splits by hour-of-day (UTC), weekday vs weekend. Report PnL per cohort.
**Day 10:** Strategy notebook documents chosen config + held-out month verification + retro.

---

## Acceptance criteria (from BUILD_PLAN §5 Phase 3)

1. Backtest harness replays a full month of KXBTC events in under 5 minutes.
2. Fee model unit-tested against ≥5 known Kalshi fee scenarios.
3. Chosen config has positive PnL on a fully held-out month with binomial p<0.05.
4. Cohort report shows hour-of-day and weekday/weekend breakdowns.
5. Overfitting guard rejected at least one candidate during the sweep — proving it works.

---

## Hard rules (carry from Sprint 1)

- No market orders. Limit-only with spread tolerance.
- Backtest must match live within 3% (Sprint 4 validates).
- NSF / Kalshi-specific errors logged as data (Sprint 1 infra already does this).
- Never deploy if testnet/prod flags are inconsistent.
- Daily journal entry under `docs/JOURNAL/`.

## Hard rules (new for Sprint 2)

- **Strategy code forbidden from importing asyncio, kalshi.rest, kalshi.pool.** Contract test enforces. This is what makes backtest=live identical.
- **No global state.** Strategy IS the state machine; state lives on `self`.
- **Every skip has a reason.** `should_enter` returns `Decision | SkipReason`, never bare `None`. Skips become backtest rows.
- **Entry price math is a gate, not advice.** A strategy can't enter at a price where `required_win_rate(entry, target, fee) > 0.85`; that's "betting on near-certainty" territory.

---

## Risks

| Risk | Mitigation |
|---|---|
| Type 1 strategy is unprofitable after fees | The playbook's reality. Extend sprint by 1 week with mean-reversion variants before declaring failure. |
| Historical data has pricing artifacts | Validate against Kalshi resolution page for 10 sample events; reject source if mismatched. |
| Sweep produces an overfit "winner" | OOS-degradation guard. Trust it; don't fall in love with high IS Sharpe. |
| Binance WS rate-limits | Public WS is generous; one connection enough. Fallback to Coinbase if degraded. |
| Strategy reaches past MarketView for "real time" | Contract test forbids asyncio/time/kalshi imports. AST walk on every test run. |

---

## Day 1-2 deliverable (this session)

Per architect directive: **~65 new tests, MarketView shape stable enough that Days 3-7 don't revisit it.**

Files to create:
- `src/phantom/strategy/{__init__,events,actions,view,base,breakeven}.py`
- `src/phantom/signals/{__init__,external,consensus}.py`
- `src/phantom/execution/{__init__,risk_validator}.py`
- `tests/test_strategy_events.py`
- `tests/test_strategy_view.py`
- `tests/test_strategy_breakeven.py`
- `tests/test_signals_external.py`
- `tests/test_signals_consensus.py`
- `tests/test_strategy_no_forbidden_imports.py` (the contract test)
