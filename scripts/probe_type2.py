"""Sprint 5 probe — Type 2 mid-window strategy diagnostic on v2 KXBTC15M data.

Walks the loader's BacktestWindows through a manual harness (one strategy
instance per window) and counts how Type 2 would have behaved on each.
Specifically reports:

  - Total windows
  - Skip-reason distribution at the entry tick
  - Entries that fired (count, sides, prices)
  - Resolution outcome of fired entries

This is a diagnostic to inform the sweep config — NOT a full backtest. No
fills, no exits, no PnL. Use sweep_type1.py for actual backtest metrics.
"""
from __future__ import annotations

import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.backtest.harness import _view
from phantom.backtest.loaders.kalshi_db import (
    RealKalshiConfig,
    generate_real_kalshi_windows,
)
from phantom.strategy import (
    EnterLimit,
    NoOp,
    Tick,
    Type2BtcMidWindow,
    WindowClose,
    WindowOpen,
)


def main() -> int:
    kalshi_db = Path("data/kxbtc15m_v2.duckdb")
    binance_db = Path("data/binance.duckdb")
    if not kalshi_db.is_file():
        print(f"ERROR: {kalshi_db} not found", file=sys.stderr)
        return 1
    if not binance_db.is_file():
        print(f"ERROR: {binance_db} not found", file=sys.stderr)
        return 1

    start = int(datetime(2026, 5, 2, tzinfo=UTC).timestamp() * 1000)
    end = int(datetime(2026, 5, 16, tzinfo=UTC).timestamp() * 1000)

    print("Loading real-Kalshi windows from v2 backfill...")
    k = duckdb.connect(str(kalshi_db), read_only=True)
    b = duckdb.connect(str(binance_db), read_only=True)
    try:
        ds = generate_real_kalshi_windows(
            k, b, start, end,
            config=RealKalshiConfig(min_trades_per_window=10),
        )
    finally:
        k.close()
        b.close()
    print(f"  windows: {len(ds.windows)}")

    # Run Type 2 with default params over each window.
    skip_reasons: Counter[str] = Counter()
    entries_yes = 0
    entries_no = 0
    entry_prices: list[int] = []
    entry_resolutions_yes_wins = 0
    entry_resolutions_yes_total = 0
    entry_resolutions_no_wins = 0
    entry_resolutions_no_total = 0
    windows_with_no_eligible_tick = 0
    entry_yes_mid_at_entry: list[int] = []

    for w, _meta in zip(ds.windows, ds.metas, strict=True):
        strat = Type2BtcMidWindow()
        strat.on_event(WindowOpen(
            market_ticker=w.market_ticker,
            window_open_at=w.window_open_at,
            window_close_at=w.window_close_at,
        ), _view(w, None, w.window_open_at, None))

        # Walk ticks; Type 2 acts on first tick at-or-after window_open+300s.
        attempted = False
        for tp in w.ticks:
            tick = Tick(
                market_ticker=w.market_ticker,
                ts=tp.ts,
                sequence=tp.sequence,
                yes_bid_cents=tp.yes_bid_cents,
                yes_ask_cents=tp.yes_ask_cents,
            )
            view = _view(w, tp, tp.ts, None)
            actions = strat.on_event(tick, view)
            if not actions:
                continue
            for a in actions:
                if isinstance(a, EnterLimit):
                    entry_prices.append(a.price_cents)
                    if a.side == "yes":
                        entries_yes += 1
                        entry_resolutions_yes_total += 1
                        if w.resolution == "yes":
                            entry_resolutions_yes_wins += 1
                    else:
                        entries_no += 1
                        entry_resolutions_no_total += 1
                        if w.resolution == "no":
                            entry_resolutions_no_wins += 1
                    # Capture yes_mid at entry tick.
                    if tp.yes_bid_cents is not None and tp.yes_ask_cents is not None:
                        entry_yes_mid_at_entry.append(
                            (tp.yes_bid_cents + tp.yes_ask_cents) // 2,
                        )
                elif isinstance(a, NoOp):
                    reason = a.reason.split(":", 1)[0]
                    skip_reasons[reason] += 1
            attempted = True
            break  # only the first eligible tick matters for Type 2

        if not attempted:
            windows_with_no_eligible_tick += 1

        strat.on_event(
            WindowClose(
                market_ticker=w.market_ticker,
                closed_at=w.window_close_at,
                resolution=w.resolution,
            ),
            _view(w, None, w.window_close_at, None),
        )

    n = len(ds.windows)
    print()
    print(f"=== Type 2 probe across {n} windows ===")
    print(f"  windows with no eligible tick (all before minute 5): "
          f"{windows_with_no_eligible_tick}")
    print()
    print("Skip reasons at the entry tick:")
    for reason, count in skip_reasons.most_common():
        print(f"  {reason:40s} {count:5d}  ({count*100/max(n,1):.1f}%)")
    print()
    print("Entries fired:")
    print(f"  YES: {entries_yes}  (of which {entry_resolutions_yes_wins} "
          f"would have won at resolution = "
          f"{entry_resolutions_yes_wins*100/max(entry_resolutions_yes_total,1):.1f}%)")
    print(f"  NO:  {entries_no}  (of which {entry_resolutions_no_wins} "
          f"would have won at resolution = "
          f"{entry_resolutions_no_wins*100/max(entry_resolutions_no_total,1):.1f}%)")
    print(f"  TOTAL: {entries_yes + entries_no} entries "
          f"({(entries_yes + entries_no)*100/max(n,1):.1f}% of windows)")
    if entry_prices:
        entry_prices.sort()
        print(f"  Entry price min/median/max: "
              f"{entry_prices[0]} / {entry_prices[len(entry_prices)//2]} / "
              f"{entry_prices[-1]}")
    if entry_yes_mid_at_entry:
        entry_yes_mid_at_entry.sort()
        print(f"  yes_mid at entry tick min/median/max: "
              f"{entry_yes_mid_at_entry[0]} / "
              f"{entry_yes_mid_at_entry[len(entry_yes_mid_at_entry)//2]} / "
              f"{entry_yes_mid_at_entry[-1]}")

    # Combined win rate (treating wins as positive for that side).
    total_entries = entry_resolutions_yes_total + entry_resolutions_no_total
    if total_entries > 0:
        total_wins = entry_resolutions_yes_wins + entry_resolutions_no_wins
        print()
        print(f"Combined entry win rate (resolution-matches-side): "
              f"{total_wins}/{total_entries} = "
              f"{total_wins*100/total_entries:.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
