# Type 1 BTC Window-Open Strategy

**Status:** Day 5 mid-sprint preview — gate logic verified against 8-scenario synthetic suite. Backtest results land in Day 10.

## Premise

At each Kalshi BTC threshold window opening (e.g. `KXBTC-26MAY1417-T90000.00`), bet directionally based on whether external (Binance+Coinbase consensus) BTC spot is materially above or below the threshold:

- Spot well above threshold → high P(YES) → buy YES at Kalshi's best ask.
- Spot well below threshold → high P(NO) → buy NO at Kalshi's (100 − yes_bid).
- Spot near threshold → skip (coinflip).

The bet is on the playbook intuition that BTC has momentum across short horizons — if it's currently +5% above a 3-hour-ahead strike, settlement is far more likely YES than NO.

## The four entry gates

| Gate | Default | Skip code |
|---|---|---|
| External feed healthy | required | `external_unhealthy` |
| BTC margin from threshold ≥ N% | `min_external_margin_pct=0.005` (0.5%) | `external_too_close_to_threshold` |
| Spread ≤ N cents | `max_spread_cents=10` | `spread_too_wide` |
| Entry price ≤ 85¢ | `max_entry_price_cents=85` | `entry_above_cap` |
| Estimated confidence ≥ required_win_rate(entry, target, fee) | `target_exit_cents=100`, `fee_cents=4.0` | `confidence_below_required_wr` |

Plus structural skips: `unparseable_ticker` (non-BTC or B-prefix), `no_yes_bid_for_no_side` (Kalshi book lacks a yes_bid when we want to buy NO), `invalid_entry_price`.

## Confidence model

```python
confidence = min(0.95, max(0.50, 0.50 + |margin_pct| * 10))
```

| BTC margin from threshold | Confidence |
|---:|---:|
| 0.5% | 0.55 |
| 1.0% | 0.60 |
| 2.0% | 0.70 |
| 5.0% | capped at 0.95 |

Day 8's sweep will likely refit this against the held-out historical month — sigmoid vs linear, slope, cap. Today's formula is a deliberately simple starting point.

## Decision space (8 scenarios)

Day 5 mid-sprint check — `uv run python scripts/dry_strategy.py`:

```
================================================================================
  Suite: 8 cases  |  passed 8  failed 0  |  pass_rate 100%
================================================================================
  name                                 expect  matched   detail
--------------------------------------------------------------------------------
  above_threshold_clear_entry          enter   OK        entered yes at 51c
  below_threshold_clear_entry          enter   OK        entered no at 50c
  near_threshold_coinflip              skip    OK        skipped: external_too_close_to_threshold
  spread_too_wide                      skip    OK        skipped: spread_too_wide
  entry_above_85c_cap                  skip    OK        skipped: entry_above_cap
  external_unhealthy                   skip    OK        skipped: external_unhealthy
  confidence_below_required            skip    OK        skipped: confidence_below_required_wr
  unparseable_ticker                   skip    OK        skipped: unparseable_ticker
--------------------------------------------------------------------------------
  decisions: 2    skips: 6
================================================================================
```

Each gate triggers in exactly the scenario it should. Two clean entries (one YES, one NO). Six recognized skip reasons. No false positives in scenarios where any gate should block. No false negatives in scenarios where all gates should pass.

## What entries look like

Both clean-entry scenarios produce exactly one `EnterLimit(action="buy")` per window:

```python
# Scenario 1: above_threshold_clear_entry
EnterLimit(
    market_ticker="KXBTC-26MAY1417-T90000.00",
    side="yes",
    price_cents=51,            # yes_ask
    count=1,
    client_order_id="t1-KXBTC-26MAY1417-T90000.00-entry-0001",
    action="buy",
)

# Scenario 2: below_threshold_clear_entry
EnterLimit(
    market_ticker="KXBTC-26MAY1417-T90000.00",
    side="no",
    price_cents=50,            # 100 - yes_bid
    count=1,
    client_order_id="t1-KXBTC-26MAY1417-T90000.00-entry-0001",
    action="buy",
)
```

## What Sprint 2 Day 8 will sweep

The strategy has eight tunables that the sweep should explore:

| Parameter | Current default | Sweep range (proposed) |
|---|---:|---|
| `max_entry_price_cents` | 85 | 70-90 step 5 |
| `min_external_margin_pct` | 0.005 | 0.001-0.02 |
| `max_spread_cents` | 10 | 2-20 step 2 |
| `target_exit_cents` | 100 | 60-100 step 10 |
| `fee_cents` | 4.0 | replace with real fee model |
| `confidence_slope` | 10.0 | 5-25 |
| `confidence_cap` | 0.95 | 0.85-0.99 |
| `size_per_entry` | 1 | beyond Sprint 2 scope |

3-fold time-series CV: train on first 12 months, validate on next 3, test on last 3. Reject any configuration with OOS Sharpe degradation >20% from in-sample.

## Known limitations

- **B-prefix "between" markets unsupported.** `parse_btc_threshold` rejects them. A separate strategy class is the right vehicle for range markets.
- **Single exit, not staggered ladders.** Day 4 ships ONE exit limit at `target_exit_cents`. The playbook's three-leg scale-out (`$0.40 → $0.60/$0.65/$0.70`) is deferred to Sprint 3.
- **Confidence model is a placeholder.** Today's `0.5 + |margin|*10` curve is intuition-driven. Day 8's sweep is the right place to fit a data-driven shape.
- **No mid-window re-evaluation.** Type 1 ignores Tick events. If BTC moves substantially after entry, the strategy holds the position — the exit limit was placed at fill-time and isn't moved.

## Next: Days 6-7 — backtest harness

The strategy's `on_event(event, view) -> tuple[Action, ...]` interface is replay-friendly by construction (Day 1-2 contract test enforces no `asyncio`, no `time`, no `kalshi.*` imports). Days 6-7 build an event-driven replay over DuckDB ticks that feeds the same strategy class identical-shape views — backtest = live.
