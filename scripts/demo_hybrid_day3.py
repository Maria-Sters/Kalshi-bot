"""Sprint 3 Day 3 end-to-end demo.

Generates hybrid windows from the local Binance cache and runs the
Sprint 2 Day 8 winning Type 1 config against them. This is the
"prove the wiring works" step before Day 5's formal mid-sprint check.

Not part of the test suite; one-shot script. Safe to delete after Day 5.
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime

import duckdb

from phantom.backtest import (
    HybridConfig,
    SweepConfig,
    generate_hybrid_windows,
    run_backtest,
)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="data/binance.duckdb")
    p.add_argument("--start", default="2025-12-01")
    p.add_argument("--end", default="2025-12-15")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    start_ms = int(datetime.fromisoformat(args.start).replace(tzinfo=UTC).timestamp() * 1000)
    end_ms = int(datetime.fromisoformat(args.end).replace(tzinfo=UTC).timestamp() * 1000)

    # Read-only so the demo can run while the backfill writer holds the file.
    conn = duckdb.connect(args.db, read_only=True)
    n_bars = conn.execute(
        "SELECT count(*) FROM klines WHERE open_ms BETWEEN ? AND ?",
        [start_ms, end_ms],
    ).fetchone()[0]
    print(f"Range: {datetime.fromtimestamp(start_ms/1000, tz=UTC)} -> "
          f"{datetime.fromtimestamp(end_ms/1000, tz=UTC)}")
    print(f"Bars in cache: {n_bars}")

    ds = generate_hybrid_windows(
        conn, start_ms, end_ms,
        config=HybridConfig(seed=args.seed, ticks_per_window=10),
    )
    print(f"Hybrid windows generated: {len(ds.windows)}")

    if not ds.windows:
        print("No windows produced. Cache may not yet cover this range.")
        conn.close()
        return 1

    yes = sum(1 for m in ds.metas if m.resolution == "yes")
    no_ = sum(1 for m in ds.metas if m.resolution == "no")
    print(f"  Resolutions: {yes} yes / {no_} no")

    btc_first = ds.metas[0].initial_btc
    btc_last = ds.metas[-1].final_btc
    print(f"  BTC drift: ${btc_first:,.2f} -> ${btc_last:,.2f}")

    cfg = SweepConfig(
        min_external_margin_pct=0.005,
        max_spread_cents=2,
        max_entry_price_cents=60,
        target_exit_cents=100,
        confidence_slope=20.0,
    )
    result = run_backtest(ds.windows, strategy_factory=cfg.make_strategy)
    mean_pnl = (
        result.total_pnl_cents / result.trade_count
        if result.trade_count else 0.0
    )
    print(
        f"Day 8 winner on hybrid windows: "
        f"trades={result.trade_count}  "
        f"win={result.win_rate*100:.1f}%  "
        f"total_pnl={result.total_pnl_cents:+.2f}c  "
        f"mean_per_trade={mean_pnl:+.2f}c  "
        f"fees={result.total_fees_cents:.2f}c"
    )
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
