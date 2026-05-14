# Type 1 BTC Window-Open Strategy

**Status:** Sprint 2 complete (Day 10, 2026-05-28). Strategy interface locked in Day 1-2, gate logic verified Day 5, backtest harness Days 6-7, parameter sweep + OOS guard Day 8, cohort analysis Day 9. **The strategy is shippable as a Sprint 3 dry-run candidate, but with explicit known fragility** — see "Production posture" below.

## Premise

At each Kalshi BTC threshold window opening (e.g. `KXBTC-26MAY1417-T90000.00`), bet directionally based on whether external (Binance+Coinbase consensus) BTC spot is materially above or below the threshold:

- Spot well above threshold → high P(YES) → buy YES at Kalshi's best ask.
- Spot well below threshold → high P(NO) → buy NO at Kalshi's (100 − yes_bid).
- Spot near threshold → skip (coinflip).

The bet is on the playbook intuition that BTC has momentum across short horizons — if it's currently +5% above a 3-hour-ahead strike, settlement is materially more likely YES than NO.

## The four entry gates

| Gate | Production value | Skip code |
|---|---|---|
| External feed healthy | required | `external_unhealthy` |
| BTC margin from threshold ≥ N% | `min_external_margin_pct=0.005` (0.5%) | `external_too_close_to_threshold` |
| Spread ≤ N cents | `max_spread_cents=2` | `spread_too_wide` |
| Entry price ≤ N¢ | `max_entry_price_cents=60` | `entry_above_cap` |
| Estimated confidence ≥ required_win_rate(entry, target, fee) | `target_exit_cents=100`, fee model = `KalshiFeeModel` | `confidence_below_required_wr` |

Plus structural skips: `unparseable_ticker` (non-BTC or B-prefix), `no_yes_bid_for_no_side` (Kalshi book lacks a yes_bid when we want to buy NO), `invalid_entry_price`.

## Confidence model (post-sweep)

```python
confidence = min(0.95, max(0.50, 0.50 + |margin_pct| * 20))
```

Day 8's sweep tested `confidence_slope` over {5, 10, 15, 20}. The winner uses **slope=20.0** — twice the Day 4 placeholder. Sigmoid alternatives weren't tested; a real-data sweep may find a non-linear shape fits better.

| BTC margin from threshold | Confidence |
|---:|---:|
| 0.5% | 0.60 |
| 1.0% | 0.70 |
| 2.0% | 0.90 |
| 2.5%+ | capped at 0.95 |

## Production config (Day 8 winner)

```python
SweepConfig(
    min_external_margin_pct=0.005,   # 0.5% BTC distance from threshold
    max_spread_cents=2,              # tighter than Day 4 default of 10
    max_entry_price_cents=60,        # tighter than Day 4 default of 85
    target_exit_cents=100,           # hold to win at resolution
    confidence_slope=20.0,           # doubled vs Day 4 default of 10
    confidence_cap=0.95,             # unchanged from default
)
```

This is the winner of `uv run python scripts/sweep_type1.py --n 500 --seed 42 --grid wide` — 1280 configs, chronological 60/20/20 split, ranked by validation mean PnL per trade with `min_trades=10` floor, then re-tested on the held-out 100-window slice.

## Sprint 2 sweep result (synthetic data)

```
Sweeping 1280 configs over 500 windows...
Split: train=300  val=100  test=100

Best config (by val): margin=0.005  spread<=2  entry<=60  target=100  slope=20.0
  Val:  46 trades  63.0% win rate  +3.32c mean PnL  sharpe 0.47
  Test: 52 trades  63.5% win rate  +3.62c mean PnL  sharpe 0.55

OOS check (mean_pnl_per_trade):
  val_metric  = 3.318
  test_metric = 3.625
  degradation = -9.2%   (test outperformed val)
  limit       = 20.0%
  PASS
```

OOS check passes: −9.2% degradation (test outperformed val) is comfortably inside the 20% limit. On synthetic data alone, the strategy clears the playbook's "99 of 100 ideas die at the sweep" gate.

## Sprint 2 cohort result (synthetic data, Day 9)

The same Day 8 winner re-run across all 500 windows (not just the 100-window test slice) breaks down dramatically by hour-of-day:

```
Overall: 261 trades  win 58.2%  total -394.56c  fees 444.56c

By hour (top 4 / bottom 4):
  05:00 UTC   11 trades  90.9% win  +30.67c mean  sharpe +3.64
  20:00 UTC    9 trades  88.9% win  +28.75c mean  sharpe +2.79
  15:00 UTC   13 trades  76.9% win  +17.45c mean  sharpe +1.49
  13:00 UTC   12 trades  75.0% win  +15.13c mean  sharpe +1.23
  ...
  19:00 UTC    9 trades  33.3% win  -26.70c mean  sharpe -1.71
  16:00 UTC   10 trades  30.0% win  -29.70c mean  sharpe -2.05
  01:00 UTC   12 trades  41.7% win  -18.28c mean  sharpe -1.27
  23:00 UTC    8 trades  37.5% win  -22.20c mean  sharpe -1.28

Session:
  Asia      91 trades  -0.35c mean
  Europe    66 trades  -0.58c mean
  US       104 trades  -3.12c mean

Weekday/Weekend:
  weekday  194 trades  -2.48c mean
  weekend   67 trades  +1.30c mean
```

The 100-window test slice that produced +3.62c mean PnL was in a friendly regime; the full series shows the strategy bleeds money in 12 of 24 hour cohorts. This is regime fragility — exactly the playbook's "performance varies dramatically by time of day" pattern — and the OOS guard didn't catch it because val and test were both in friendly regimes.

**Important caveat about timestamps:** the synthetic generator anchors at epoch 0 (1970-01-01 UTC). Hour-of-day labels are correct *as UTC hours*, but the calendar names ("Saturday", "16:00 UTC") have no real-world meaning until Sprint 3's real-data loader lands. What this result proves is the *mechanic* — there are exploitable regimes in the data — not that any specific UTC hour is the problem.

## Production posture

The strategy is shippable as a Sprint 3 dry-run candidate **with explicit understanding** that:

1. Synthetic-data sweep is necessary but not sufficient. Real-data sweep is the gate before any live trade. Sprint 3 ships the DuckDB loader; Sprint 4 re-runs the sweep on real data.

2. Cohort analysis should run on real data before dry-run. If real data shows the same regime fragility, a time-of-day skip filter goes in before Sprint 4 launches.

3. The OOS-degradation guard is necessary but not sufficient. Day 9 demonstrated a config passing OOS while failing cohort stability. Sprint 3 should extend `run_full_pipeline` to gate on worst-cohort PnL alongside val→test degradation.

4. Confidence model is still simple. Real-data sweep may find a sigmoid curve fits better than the current linear `0.5 + |margin| * 20`. Hold a budget for refit.

## What entries look like (live and backtest, byte-identical)

```python
# YES entry (BTC above threshold)
EnterLimit(
    market_ticker="KXBTC-26MAY1417-T90000.00",
    side="yes",
    price_cents=51,            # yes_ask
    count=1,
    client_order_id="t1-KXBTC-26MAY1417-T90000.00-entry-0001",
    action="buy",
)

# NO entry (BTC below threshold)
EnterLimit(
    market_ticker="KXBTC-26MAY1417-T90000.00",
    side="no",
    price_cents=50,            # 100 - yes_bid
    count=1,
    client_order_id="t1-KXBTC-26MAY1417-T90000.00-entry-0001",
    action="buy",
)
```

The strategy's `on_event(event, view) -> tuple[Action, ...]` interface is replay-friendly by construction. The Day 1-2 contract test (`tests/test_strategy_no_forbidden_imports.py`) forbids `asyncio`, `time`, and `kalshi.*` imports in `strategy/` and `signals/`. Same strategy class drives backtest and live; the only difference is who builds the `MarketView`.

## Decision space — 8-scenario regression (Day 5, still green)

`uv run python scripts/dry_strategy.py`:

```
================================================================================
  Suite: 8 cases  |  passed 8  failed 0  |  pass_rate 100%
================================================================================
  above_threshold_clear_entry          enter   OK
  below_threshold_clear_entry          enter   OK
  near_threshold_coinflip              skip    OK
  spread_too_wide                      skip    OK
  entry_above_85c_cap                  skip    OK   (now triggers ≥60c with prod config)
  external_unhealthy                   skip    OK
  confidence_below_required            skip    OK
  unparseable_ticker                   skip    OK
================================================================================
```

Every gate triggers in exactly the scenario it should. The Day 4 → Day 8 parameter changes did not break any scenario — they tightened gates that already exist, not introduced new logic.

## Known limitations

- **Regime fragility on synthetic data.** Day 9's cohort analysis shows wide hour-of-day variance even on synthetic data; the strategy lacks any mechanism to recognize or skip unfavorable regimes. Sprint 3+ may add a time-of-day skip filter once real-data cohorts confirm the pattern.
- **Synthetic data is not real BTC.** All Sprint 2 results are on a geometric-random-walk-with-tanh-mapping generator. Sprint 3 ships the real-data DuckDB loader; the same sweep + cohort pipeline runs unchanged on real data.
- **B-prefix "between" markets unsupported.** `parse_btc_threshold` rejects them. A separate strategy class is the right vehicle for range markets.
- **Single exit, not staggered ladders.** Day 4 ships one exit limit at `target_exit_cents`. The playbook's three-leg scale-out (`$0.40 → $0.60/$0.65/$0.70`) is deferred to Sprint 3.
- **No mid-window re-evaluation.** Type 1 ignores Tick events after entry. If BTC moves substantially mid-window, the strategy holds the position — the exit limit was placed at fill-time and isn't moved.
- **Linear confidence model.** `0.5 + |margin| * 20` is a fit of one parameter. Sigmoid or piecewise-linear may fit real data better; budget Sprint 3 cycles for a refit.
- **No position sizing.** All entries are 1 contract. Kelly-fraction sizing exists in `breakeven.kelly_fraction` but isn't wired in — out-of-scope for Sprint 2.

## What real-data sweep would tell us

The Sprint 2 result is necessary but not sufficient. Sprint 3 ships the real-data DuckDB loader; running the same sweep + cohort pipeline against real KXBTC history will answer:

1. **Does the confidence-slope=20 finding hold?** Synthetic data has a tanh-clipped mid; real BTC moves are heavier-tailed. The slope that maximizes synthetic mean PnL may be too aggressive (or too timid) on real moves. Range of plausible slopes to test: 10-30.

2. **Does the hour-of-day pattern have real edges?** Day 9's findings are inside synthetic noise — the generator doesn't model any real BTC microstructure. If real data shows the same magnitude of cohort variance, that's an actionable skip filter; if not, the cohort code is still useful as a diagnostic but doesn't change strategy behavior.

3. **Where does the OOS guard actually fire?** Day 8's synthetic data passed −9.2%. Real data has structural breaks (halvings, regulatory news, weekday-vs-weekend volume) that may push OOS-degradation past 20% on a much larger fraction of configs. If most configs fail the guard, the strategy needs more degrees of freedom or a richer feature set.

4. **Are the fees right?** `KalshiFeeModel` uses `7c * P * (1-P)` per contract. Real fee schedules may have minimum thresholds, volume tiers, or per-action surcharges that change the breakeven math. Backtest-to-live reconciliation (Sprint 4) is where we'll spot any mismatch.

## Next: Sprint 3

Sprint 3 ships:
1. **Real-data DuckDB loader** — `BacktestWindow.from_duckdb(connection, market_filter, time_range)` reads Sprint 1's backfill table.
2. **Staggered exit ladders** — the playbook's `$0.40 → $0.60/$0.65/$0.70` three-leg scale-out replaces the current single-exit.
3. **Cohort gate on `run_full_pipeline`** — reject configs whose worst hour-cohort mean PnL is below a configurable floor.
4. **Live-pool integration** — wire the Sprint 1 `Pool` into Sprint 2's strategy event stream, so live runs produce the same `MarketView` shape that backtest replays do.
5. **Re-run the sweep on real data**, document the new winner, refresh this notebook.

Sprint 4 is dry-run on demo with real account credentials. Sprint 5 is the first $50 live launch.
