"""Sprint 3 Day 5 mid-sprint check on real-BTC hybrid windows.

Drives Type 1 (Day 8 winning config) through every hybrid window in a
configurable date range and tabulates the decision distribution:

  - Entries: count of `EnterLimit` actions
  - Skips:   `NoOp.reason` histogram (e.g. external_too_close_to_threshold,
            spread_too_wide, entry_above_cap, confidence_below_required_wr, ...)

This is the Day 5 sanity check from `docs/SPRINTS/sprint-3.md`: if real
BTC data produces zero entries, the gates are too tight for live and
need tuning before the Day 8 sweep. The script is intentionally NOT a
backtest — it doesn't simulate fills or compute PnL. It only verifies
that the strategy's decision logic is healthy on real-BTC inputs.

Usage:
    uv run python scripts/midcheck_hybrid.py
    uv run python scripts/midcheck_hybrid.py --start 2026-04-01 --end 2026-05-01
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import UTC, datetime

import duckdb

from phantom.backtest import HybridConfig, SweepConfig, generate_hybrid_windows
from phantom.strategy.actions import EnterLimit, NoOp
from phantom.strategy.events import WindowOpen
from phantom.strategy.view import MarketView

# Day 8 winning config (also documented in scripts/cohort_type1.py).
DAY8_WINNER = SweepConfig(
    min_external_margin_pct=0.005,
    max_spread_cents=2,
    max_entry_price_cents=60,
    target_exit_cents=100,
    confidence_slope=20.0,
)


def _parse_iso(s: str) -> int:
    """ISO date string → epoch ms (UTC)."""
    return int(datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp() * 1000)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="data/binance.duckdb")
    p.add_argument("--start", default="2026-04-01",
                   help="ISO start date (UTC; default 2026-04-01)")
    p.add_argument("--end", default="2026-05-01",
                   help="ISO end date (UTC; default 2026-05-01)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--ticks-per-window", type=int, default=10)
    args = p.parse_args(argv)

    start_ms = _parse_iso(args.start)
    end_ms = _parse_iso(args.end)

    conn = duckdb.connect(args.db, read_only=True)
    ds = generate_hybrid_windows(
        conn, start_ms, end_ms,
        config=HybridConfig(seed=args.seed, ticks_per_window=args.ticks_per_window),
    )
    conn.close()

    print(f"Range: {args.start} -> {args.end}")
    print(f"Hybrid windows: {len(ds.windows)}")
    if not ds.windows:
        print("\nFAIL: no windows generated. Check that the cache covers this range.")
        return 1

    entries = 0
    # Bucket by reason CODE (the part before `:`). Type 1 emits reasons
    # like "external_too_close_to_threshold:margin_pct=0.0047 min=0.005";
    # the parameters change every window, but the code is the bucket.
    skips_by_code: Counter[str] = Counter()
    other_actions: Counter[str] = Counter()

    for window in ds.windows:
        strat = DAY8_WINNER.make_strategy()
        first_tick = window.ticks[0]
        view = MarketView(
            market_ticker=window.market_ticker,
            yes_bid_cents=first_tick.yes_bid_cents,
            yes_ask_cents=first_tick.yes_ask_cents,
            window_open_at=window.window_open_at,
            window_close_at=window.window_close_at,
            now=window.window_open_at,
            recent_kalshi_ticks=(),
            external=window.external_at_open,
            position=None,
        )
        event = WindowOpen(
            market_ticker=window.market_ticker,
            window_open_at=window.window_open_at,
            window_close_at=window.window_close_at,
        )
        for action in strat.on_event(event, view):
            if isinstance(action, EnterLimit):
                entries += 1
            elif isinstance(action, NoOp):
                code = (action.reason or "<no reason>").split(":", 1)[0]
                skips_by_code[code] += 1
            else:
                other_actions[type(action).__name__] += 1

    n = len(ds.windows)
    total_skips = sum(skips_by_code.values())
    print(f"\nEntries: {entries:>5}  ({entries / n * 100:.1f}% of windows)")
    print(f"Skips:   {total_skips:>5}  ({total_skips / n * 100:.1f}% of windows)")

    if skips_by_code:
        print("\nSkip code histogram (descending):")
        for code, count in sorted(skips_by_code.items(), key=lambda x: -x[1]):
            pct = count / n * 100
            print(f"  {count:>5}  ({pct:>5.1f}%)  {code}")

    if other_actions:
        print("\nUnexpected action types from on_event (Type 1 should not emit these "
              "for a WindowOpen):")
        for action_type, count in other_actions.items():
            print(f"  {count:>5}  {action_type}")

    # Pass criteria:
    #   - Entries > 0 (gates aren't impossibly tight on real-BTC data)
    #   - No unexpected action types (Type 1 emits EnterLimit | NoOp only at open)
    if entries == 0:
        print("\nFAIL: zero entries on real-BTC data. Gates need tuning before "
              "the Day 8 sweep.")
        return 1
    if other_actions:
        print("\nFAIL: Type 1 produced unexpected action types. Investigate "
              "before Day 8.")
        return 1

    print("\nPASS: Type 1 produces a sensible entry/skip distribution on "
          "real-BTC hybrid windows.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
