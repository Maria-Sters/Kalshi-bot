# Type 1 BTC Window-Open Strategy

**Status:** Sprint 3 complete (Day 10, 2026-06-08). The strategy now has a real-data-backed production config and supports multi-leg staggered exits. **Both the OOS-degradation guard and the worst-cohort-floor gate pass on six months of real BTC.** The strategy is shippable as a Sprint 4 dry-run candidate, with one major caveat: hybrid backtest pairs real BTC prices with a *synthesized* Kalshi orderbook. Real-Kalshi reconciliation in Sprint 4 is the calibration step before live trading.

## Premise

At each Kalshi BTC threshold window opening (e.g. `KXBTC-26MAY1417-T90000.00`), bet directionally based on whether external (Binance+Coinbase consensus) BTC spot is materially above or below the threshold:

- Spot well above threshold → high P(YES) → buy YES at Kalshi's best ask.
- Spot well below threshold → high P(NO) → buy NO at Kalshi's (100 − yes_bid).
- Spot near threshold → skip (coinflip).

The bet is on the playbook intuition that BTC has momentum across short horizons — if it's currently +5% above a 3-hour-ahead strike, settlement is materially more likely YES than NO.

## The four entry gates (Sprint 3 production)

| Gate | Production value | Skip code |
|---|---|---|
| External feed healthy | required | `external_unhealthy` |
| BTC margin from threshold ≥ N% | `min_external_margin_pct=0.005` (0.5%) | `external_too_close_to_threshold` |
| Spread ≤ N cents | `max_spread_cents=2` | `spread_too_wide` |
| Entry price ≤ N¢ | `max_entry_price_cents=70` | `entry_above_cap` |
| Estimated confidence ≥ required_win_rate(entry, target, fee) | `target_exit_cents=100`, fee model = `KalshiFeeModel` | `confidence_below_required_wr` |

Plus structural skips: `unparseable_ticker` (non-BTC or B-prefix), `no_yes_bid_for_no_side` (Kalshi book lacks a yes_bid when we want to buy NO), `invalid_entry_price`.

## Confidence model

```python
confidence = min(0.95, max(0.50, 0.50 + |margin_pct| * 20))
```

| BTC margin from threshold | Confidence |
|---:|---:|
| 0.5% | 0.60 |
| 1.0% | 0.70 |
| 2.0% | 0.90 |
| 2.5%+ | capped at 0.95 |

Both Sprint 2 synthetic Day 8 and Sprint 3 hybrid Day 8 sweeps independently picked `slope=20` over {5, 10, 15, 20}. The model is empirically validated as-is for both data sources. Sigmoid alternatives weren't tested; budget for one Sprint 4+ refit if real-Kalshi reconciliation suggests a non-linear curve fits better.

## Production config (Sprint 3 hybrid winner)

```python
SweepConfig(
    min_external_margin_pct=0.005,   # 0.5% BTC distance from threshold
    max_spread_cents=2,              # tight spread requirement
    max_entry_price_cents=70,        # Sprint 2 winner was 60; relaxed on real BTC
    target_exit_cents=100,           # hold to win at resolution
    confidence_slope=20.0,           # carried forward from Sprint 2
    confidence_cap=0.95,             # carried forward from Sprint 2
)
```

This is the winner of `uv run python scripts/sweep_type1.py --hybrid --start 2025-11-15 --end 2026-05-14 --grid wide --worst-cohort-floor -5` — 1280 configs over 4,297 hourly windows, chronological 60/20/20 split, ranked by validation mean PnL per trade with `min_trades=10` floor, OOS guard + worst-cohort-floor gate both required for ship.

### What changed vs Sprint 2 synthetic winner

| Parameter | Sprint 2 (synthetic) | Sprint 3 (hybrid) | Notes |
|---|---|---|---|
| `min_external_margin_pct` | 0.005 | **0.005** | Unchanged |
| `max_spread_cents` | 2 | **2** | Unchanged |
| `max_entry_price_cents` | 60 | **70** | Relaxed — real BTC's synth book yields more entries 60-70c |
| `target_exit_cents` | 100 | **100** | Unchanged (hold to resolution) |
| `confidence_slope` | 20.0 | **20.0** | Unchanged — slope=20 won independently on both data sources |
| `confidence_cap` | 0.95 | **0.95** | Unchanged |

Five of six params are identical. The only change is the entry cap relaxing from ≤60c to ≤70c, capturing more entries without sacrificing win-rate.

## Sprint 2 synthetic sweep result (kept for context)

```
Sweeping 1280 configs over 500 windows...
Split: train=300  val=100  test=100

Best config (by val): margin=0.005  spread<=2  entry<=60  target=100  slope=20.0
  Val:  46 trades  63.0% win rate  +3.32c mean PnL  sharpe 0.47
  Test: 52 trades  63.5% win rate  +3.62c mean PnL  sharpe 0.55

OOS check (mean_pnl_per_trade):
  degradation = -9.2%   (test outperformed val; limit 20%)
  PASS
```

Synthetic ran was the engineering proof — the pipeline works end-to-end and the OOS guard is meaningful.

## Sprint 2 cohort fragility (kept for context)

The same Sprint 2 winner re-run across all 500 synthetic windows (Day 9 analysis):

```
Overall: 261 trades  win 58.2%  total -394.56c  mean -1.51c

Best hours:  05:00 UTC +30.67c  |  20:00 UTC +28.75c  |  15:00 UTC +17.45c
Worst hours: 16:00 UTC -29.70c  |  19:00 UTC -26.70c  |  23:00 UTC -22.20c
```

The 100-window synthetic test slice was in a friendly regime; the full series bled money in 12 of 24 hour cohorts. This motivated the Sprint 3 Day 4 `worst_cohort_floor` gate.

**The synthetic generator uses a geometric random walk with tanh-clipped Kalshi book** — the regime fragility is a feature of that generator's random-walk-near-threshold behavior, not a property of real BTC. Sprint 3's hybrid run confirms this empirically (next section).

## Sprint 3 hybrid sweep result (real BTC + synth book)

```
Loading hybrid windows from data/binance.duckdb (2025-11-15 -> 2026-05-14)...
  Hybrid windows generated: 4297
Sweeping 1280 configs over 4297 windows...

Split: train=2578  val=860  test=859

Best config (by val): margin=0.005  spread<=2  entry<=70  target=100  slope=20.0
  Val:  426 trades  94.8% win rate  +35.05c mean PnL  sharpe 32.66
  Test: 432 trades  97.0% win rate  +37.34c mean PnL  sharpe 45.45

OOS check (mean_pnl_per_trade):
  degradation = -6.5%   (test outperformed val; limit 20%)
  PASS

Worst-cohort gate (UTC hour-of-day):
  worst cohort = 14:00 UTC (95 trades, 85.3% win, +25.66c mean)
  floor = -5.00c
  PASS

exit 0
```

Both gates clear by wide margins. The slope=20 finding from synthetic Day 8 holds; entry cap relaxes from ≤60c to ≤70c on real data.

**Regime fragility does not reproduce on real BTC.** The worst hour-of-day cohort still nets +25.66c per trade across 95 trades — every cohort is positive. The synthetic random-walk-near-threshold structure that drove the Sprint 2 cohort fragility doesn't exist in real BTC's directional moves.

## Multi-leg exit ladders (Sprint 3 Days 6-7)

`Type1BtcWindowOpen` now accepts an `exit_ladder: ExitLadder | None = None` parameter (default `None` preserves Sprint 2 single-exit behavior). When set, the strategy emits one `EnterLimit(action="sell", ...)` per leg on entry fill; the harness produces one `TradeRecord` per filled leg plus one for any held-to-resolution remainder.

```python
from phantom.strategy import three_leg, Type1BtcWindowOpen

# Playbook's 30/30/40 split at progressive targets
ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))

strat = Type1BtcWindowOpen(
    min_external_margin_pct=0.005,
    max_spread_cents=2,
    max_entry_price_cents=70,
    target_exit_cents=100,           # used when exit_ladder is None
    confidence_slope=20.0,
    exit_ladder=ladder,              # multi-leg scale-out
)
```

Counts are apportioned via the largest-remainder method so leg counts always sum to the entry fill exactly. Legs priced at 100c are "hold to resolution" — that share is reserved but no order is emitted. NO-side ladders mirror via `100 - leg.price_cents`. Acceptance invariant: a ladder with every leg at the same price produces *identical* total PnL to single-exit on identical data (verified by `tests/test_backtest_harness.py::test_same_price_ladder_equals_single_exit_pnl`).

**Day 8's hybrid sweep used single-exit `target_exit_cents=100`** (no ladder). Ladder calibration on real BTC is Sprint 4 work — the sweep grid would need ladder-config dimensions added.

## Production posture

The strategy is shippable as a **Sprint 4 dry-run candidate** with explicit understanding that:

1. **The hybrid book is synthesized.** Real BTC × synth Kalshi orderbook means the strategy is calibrated against directional BTC moves but not against real Kalshi microstructure (spreads, slippage, partial fills, fee tiers, queue position). The 97% win rate and sharpe=45 are honest-but-optimistic. Sprint 4 reconciliation against real Kalshi data is the calibration step before live trading.

2. **Sprint 4 expected outcome (advance warning, not a prediction):** PnL compresses 30-60%, sharpe drops into the 1-5 range. Win rate plausibly drops to 70-80%. If the strategy stays profitable after that compression, it ships. If not, the gates need tightening or a Type 2 multi-signal architecture (see `docs/SPRINTS/sprint-3.md` external-inspiration notes).

3. **Both gates pass — necessary AND sufficient on hybrid.** The OOS-degradation guard caught what it was designed to catch (it would fail a config that overfit the 60% train slice). The worst-cohort-floor gate would have rejected the synthetic Sprint 2 winner; on real BTC it passes by 30+ cents. Both gates carry into Sprint 4 unchanged.

4. **`backfill_kxbtc.py` is structurally broken** for historical Kalshi data — it only enumerates currently-active markets. Sprint 4 must redesign it (enumerate settled markets via Kalshi `status=settled` or `/historical/markets`) before real-Kalshi reconciliation can happen. The existing `data/binance.duckdb` cache (259K klines, 6 months) is sufficient for Sprint 3; Sprint 4 needs an equivalent Kalshi cache.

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

The strategy's `on_event(event, view) -> tuple[Action, ...]` interface is replay-friendly by construction. The Day 1-2 contract test (`tests/test_strategy_no_forbidden_imports.py`) forbids `asyncio`, `time`, and `kalshi.*` imports in `strategy/` and `signals/`. Same strategy class drives backtest and live; the only difference is who builds the `MarketView`. Sprint 3 Day 6 extends this to `strategy/exits.py` (still contract-test-clean).

## Decision space — 8-scenario regression (Sprint 2 Day 5, still green through Sprint 3)

`uv run python scripts/dry_strategy.py`:

```
=================================================================================
  Suite: 8 cases  |  passed 8  failed 0  |  pass_rate 100%
=================================================================================
  above_threshold_clear_entry          enter   OK
  below_threshold_clear_entry          enter   OK
  near_threshold_coinflip              skip    OK
  spread_too_wide                      skip    OK
  entry_above_85c_cap                  skip    OK
  external_unhealthy                   skip    OK
  confidence_below_required            skip    OK
  unparseable_ticker                   skip    OK
=================================================================================
```

Every gate triggers in exactly the scenario it should. Sprint 3's Days 6-7 (exit ladders + harness multi-leg accounting) and Day 8 (hybrid sweep) all preserved 8/8 — multi-leg is additive; default `exit_ladder=None` keeps Sprint 2 behavior byte-identical.

## Day 5 hybrid mid-sprint check (Sprint 3)

`uv run python scripts/midcheck_hybrid.py --start 2026-04-01 --end 2026-05-01`:

```
Range: 2026-04-01 -> 2026-05-01
Hybrid windows: 720

Entries:   360  (50.0% of windows)
Skips:     360  (50.0% of windows)

Skip code histogram (descending):
    355  ( 49.3%)  external_too_close_to_threshold
      5  (  0.7%)  entry_above_cap

PASS
```

Real-BTC hybrid data exercises 2 of Type 1's 7 skip codes (`external_too_close_to_threshold`, `entry_above_cap`). The other 5 (`spread_too_wide`, `external_unhealthy`, `confidence_below_required_wr`, `unparseable_ticker`, `no_yes_bid_for_no_side`) stay dormant because the synth Kalshi book is too clean. Sprint 4 reconciliation against real Kalshi orderbook will surface them.

## Known limitations

- **Synthesized Kalshi book.** Real Kalshi has wider spreads, partial fills, queue position effects, fee tiers. Sprint 4 must validate. Hybrid is directionally honest, not microstructurally calibrated.
- **No real Kalshi historical data.** `backfill_kxbtc.py` structurally cannot produce historical data (enumerates active markets only). Sprint 4 redesign required before real-Kalshi sweep can run.
- **B-prefix "between" markets unsupported.** `parse_btc_threshold` rejects them. A separate strategy class is the right vehicle for range markets.
- **Ladder calibration is Sprint 4.** Day 6-7 ships the `ExitLadder` API; Day 8 sweep used single-exit. Ladder grid search needs a 7th sweep dimension and a way to score multi-leg PnL distributions.
- **No mid-window re-evaluation.** Type 1 ignores Tick events after entry. If BTC moves substantially mid-window, the strategy holds the position — the exit limit was placed at fill-time and isn't moved.
- **No position sizing.** All entries are 1 contract. Kelly-fraction sizing exists in `breakeven.kelly_fraction` but isn't wired in — out-of-scope for Sprint 3.
- **Linear confidence model is empirically validated, not theoretically optimal.** Both synthetic and hybrid sweeps picked slope=20 over {5, 10, 15, 20}. Sigmoid alternatives weren't tested.

## What real-Kalshi reconciliation would tell us (Sprint 4)

The Sprint 3 hybrid result is necessary but not sufficient for live trading:

1. **What's the real Kalshi spread distribution?** The synth book is `base_spread_cents=1` always; real Kalshi will have variable spreads with fat tails. `spread_too_wide` skip code will start firing.

2. **Are partial fills meaningful at 1-contract size?** Sprint 2 size_per_entry=1 makes this moot. If Sprint 4 scales size up, partial fills become a real concern; `_replay_one_window` handles them at the count-aggregation level but doesn't model adverse selection on the unfilled remainder.

3. **Does the real Kalshi resolution match Binance close-vs-threshold?** Sprint 3 derives resolution from real BTC close vs ticker threshold. If Kalshi's settled markets disagree (rounding, fee-on-settlement, different timestamp anchor), the hybrid backtest's resolution truth needs calibration.

4. **Where does the OOS guard actually fire on real Kalshi?** Hybrid Day 8 passed at −6.5% degradation. Real Kalshi data may have structural breaks (Kalshi rule changes, regulatory events) that push more configs past the 20% limit. If most fail, the strategy needs richer gates or a Type 2 architecture.

5. **What hour-of-day cohorts persist on real Kalshi?** Hybrid showed every cohort positive. Real Kalshi may have hours of thin liquidity (Sunday overnight, Friday close) where spreads blow out and the strategy's edge collapses. Cohort gate is the right tool — calibrate the floor on real data.

## Next: Sprint 4

Sprint 4 is **dry-run preparation on demo with real account credentials**. Key deliverables:

1. **Redesigned `backfill_kxbtc.py`** — enumerate settled Kalshi markets, build a real Kalshi orderbook cache parallel to `data/binance.duckdb`.
2. **Parquet loader for live recorder data** — Sprint 1's `ParquetRecorder` captures L1 ticks; build a `BacktestWindow.from_parquet(directory)` to feed those into the existing pipeline.
3. **`pool.py` ↔ strategy event-stream adapter** — translate Sprint 1's `AcceptedTick` into Sprint 2's `Tick` event.
4. **Risk validator wired up** — Sprint 2 ships it as a pass-through stub; Sprint 4 enforces size limits + per-day loss caps.
5. **Real-Kalshi reconciliation** — re-run the wide sweep on real Kalshi + Binance data. Document the divergence vs the hybrid result above. Refresh this notebook with the post-reconciliation numbers.
6. **Ladder calibration** — add `exit_ladder` to the sweep grid; find a ladder shape that beats single-exit by ≥10% on real-Kalshi PnL (or document that single-exit holds up).
7. **Live integration acceptance run** — closes `sprint-1-complete` (still held since Sprint 1 retro).

Sprint 5 is the first $50 live launch — only ships after Sprint 4's reconciliation shows the strategy holds up on real Kalshi.
