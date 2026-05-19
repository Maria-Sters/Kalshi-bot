"""Offline alpha-source experiment: model edge vs settled outcomes.

Sprint 5 Day 8 Task 2b. The (b)+(c) thesis: KXBTC B-prefix range bins
should price at the external-implied probability, and a log-normal
model fed with consensus-external realized vol may produce a better
estimate than what the orderbook implies. This script replays banked
B-prefix windows against the model and emits a CSV the operator can
analyze (and a summary by edge band) to test whether positive edges
actually correlate with above-market YES rates.

Flow:
  1. Load range-aware windows from data/kalshi_kxbtc.duckdb via the
     Day-8 Task-2a loader. Filter to B-prefix bins (cap_strike_usd
     present). Resolution is computed from consensus-external close
     price at the window's close_ms.
  2. For each (window, tick):
     a. Look up the consensus spot at the tick's timestamp.
     b. Read the last `vol_lookback_minutes` of consensus 1m closes
        ending at the tick — annualize via realized_volatility().
     c. Compute the model probability via bin_implied_probability().
     d. Compute the orderbook mid from the tick's reconstructed
        bid/ask (note: the kalshi_db loader synthesizes bid/ask from
        observed trade prices via +/- spread/2, so this is a noisy
        proxy for the actual book; refinement is a follow-up).
     e. edge_cents = implied_prob * 100 - mid_cents.
  3. Emit one CSV row per tick + a summary that buckets observations
     by edge and reports actual_yes_rate vs implied/mid in each bucket.

The CSV is the artifact for downstream analysis. The summary is for
a quick eyeball: if rows where the model says edge=+5c (implied >>
market) settle YES at a higher rate than the market would predict,
the model has signal. If actual_yes_rate tracks mid/100 better than
implied across all buckets, the model is just adding noise.

Read-only against the local DBs; no orders placed, no network calls.

Usage:
    uv run python scripts/experiment_alpha_source.py \\
        --start 2026-05-15 --end 2026-05-17

    # Custom output + skip Coinbase (single-source vol):
    uv run python scripts/experiment_alpha_source.py \\
        --start 2026-05-15 --end 2026-05-17 \\
        --no-coinbase --output /tmp/alpha_v1.csv \\
        --vol-lookback-minutes 60
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.backtest.loaders.binance_historical import open_binance_db
from phantom.backtest.loaders.coinbase_historical import open_coinbase_db
from phantom.backtest.loaders.consensus_external import (
    ExternalKlineSource,
    lookup_consensus_at,
    read_consensus_klines,
)
from phantom.backtest.loaders.kalshi_db import (
    RealKalshiConfig,
    generate_real_kalshi_windows,
)
from phantom.signals.realized_vol import realized_volatility
from phantom.strategy.bin_probability import (
    bin_implied_probability,
    edge_cents,
)

# CSV columns - keep this list in sync with the field order written below.
CSV_COLUMNS = [
    "ticker",
    "tick_ts_ms",
    "window_open_ms",
    "window_close_ms",
    "seconds_to_close",
    "floor_usd",
    "cap_usd",
    "spot_usd",
    "sigma_annualized",
    "vol_sample_count",
    "implied_prob",
    "yes_bid_cents",
    "yes_ask_cents",
    "mid_cents",
    "edge_cents",
    "settled_yes",
]

# Edge buckets for the summary, in cents. Each row's |edge| lands in
# exactly one bucket (or the catch-all > 20c bucket).
EDGE_BUCKETS = [
    (-100.0, -20.0, "<=-20"),
    (-20.0, -10.0, "(-20,-10]"),
    (-10.0, -5.0, "(-10,-5]"),
    (-5.0, -2.0, "(-5,-2]"),
    (-2.0, 0.0, "(-2,0)"),
    (0.0, 2.0, "[0,2)"),
    (2.0, 5.0, "[2,5)"),
    (5.0, 10.0, "[5,10)"),
    (10.0, 20.0, "[10,20)"),
    (20.0, 100.0, ">=20"),
]


def _date_to_ms(date_str: str, end_of_day: bool = False) -> int:
    """Convert YYYY-MM-DD to epoch ms at UTC midnight (or end-of-day)."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59, microsecond=999_000)
    return int(dt.timestamp() * 1000)


def _realized_vol_at(
    sources: Sequence[ExternalKlineSource],
    ts_ms: int,
    lookback_minutes: int,
    min_samples: int,
) -> tuple[float | None, int]:
    """Annualized realized vol from consensus bars in the prior N minutes.

    Returns `(sigma_or_None, sample_count)`. None sigma means the
    consensus had too few bars in the lookback window to estimate vol
    (e.g., backfill gap), so the caller should skip the tick.
    """
    # +5min lookback padding lets the first bar at the lookback edge be
    # included even if its open_ms is slightly inside the boundary.
    lookback_ms = (lookback_minutes + 5) * 60_000
    bars = read_consensus_klines(sources, ts_ms - lookback_ms, ts_ms)
    if len(bars) < min_samples:
        return None, len(bars)
    closes = [b.close_price for b in bars]
    sigma = realized_volatility(
        closes, interval_seconds=60, min_samples=min_samples,
    )
    return sigma, len(bars)


def _compute_rows(
    kalshi_conn: duckdb.DuckDBPyConnection,
    external_sources: list[ExternalKlineSource],
    start_ms: int,
    end_ms: int,
    *,
    vol_lookback_minutes: int = 30,
    min_vol_samples: int = 10,
) -> tuple[list[dict[str, object]], dict[str, int]]:
    """Generate per-tick alpha-source rows for B-prefix bins.

    Returns `(rows, counters)` where `counters` is a diagnostic dict
    with: bins_total, bins_b_prefix, ticks_total, ticks_emitted,
    ticks_skipped_no_spot, ticks_skipped_no_vol, ticks_skipped_no_bidask.
    """
    config = RealKalshiConfig(window_seconds=3600)
    # generate_real_kalshi_windows requires a binance_conn positional even
    # when external_sources is supplied (it then ignores binance_conn).
    # Pass the first source's conn to be explicit about the intent.
    placeholder_conn = external_sources[0].conn
    dataset = generate_real_kalshi_windows(
        kalshi_conn, placeholder_conn,
        start_ms, end_ms,
        config=config,
        external_sources=external_sources,
    )

    counters = {
        "bins_total": 0,
        "bins_b_prefix": 0,
        "ticks_total": 0,
        "ticks_emitted": 0,
        "ticks_skipped_no_spot": 0,
        "ticks_skipped_no_vol": 0,
        "ticks_skipped_no_bidask": 0,
    }

    rows: list[dict[str, object]] = []
    for window in dataset.windows:
        counters["bins_total"] += 1
        if window.cap_strike_usd is None:
            continue
        counters["bins_b_prefix"] += 1
        floor = window.strike_usd
        cap = window.cap_strike_usd
        if floor is None:
            continue
        settled_yes = 1 if window.resolution == "yes" else 0
        window_open_ms = int(window.window_open_at * 1000)
        window_close_ms = int(window.window_close_at * 1000)

        for tick in window.ticks:
            counters["ticks_total"] += 1
            if tick.yes_bid_cents is None or tick.yes_ask_cents is None:
                counters["ticks_skipped_no_bidask"] += 1
                continue
            ts_ms = int(tick.ts * 1000)

            spot_lookup = lookup_consensus_at(external_sources, ts_ms)
            if spot_lookup is None:
                counters["ticks_skipped_no_spot"] += 1
                continue
            sigma, n_bars = _realized_vol_at(
                external_sources, ts_ms,
                vol_lookback_minutes, min_vol_samples,
            )
            if sigma is None:
                counters["ticks_skipped_no_vol"] += 1
                continue

            seconds_to_close = max(0.0, window.window_close_at - tick.ts)
            implied = bin_implied_probability(
                spot=spot_lookup.price,
                floor=floor, cap=cap,
                seconds_to_close=seconds_to_close,
                annualized_vol=sigma,
            )
            mid_cents = (tick.yes_bid_cents + tick.yes_ask_cents) / 2.0
            edge = edge_cents(
                implied_probability=implied,
                orderbook_mid_cents=round(mid_cents),
            )

            rows.append({
                "ticker": window.market_ticker,
                "tick_ts_ms": ts_ms,
                "window_open_ms": window_open_ms,
                "window_close_ms": window_close_ms,
                "seconds_to_close": round(seconds_to_close, 2),
                "floor_usd": floor,
                "cap_usd": cap,
                "spot_usd": round(spot_lookup.price, 4),
                "sigma_annualized": round(sigma, 6),
                "vol_sample_count": n_bars,
                "implied_prob": round(implied, 6),
                "yes_bid_cents": tick.yes_bid_cents,
                "yes_ask_cents": tick.yes_ask_cents,
                "mid_cents": round(mid_cents, 2),
                "edge_cents": round(edge, 4),
                "settled_yes": settled_yes,
            })
            counters["ticks_emitted"] += 1
    return rows, counters


def _bucket_label(edge: float) -> str:
    """Map a per-row edge_cents into the EDGE_BUCKETS label it belongs to."""
    for lo, hi, label in EDGE_BUCKETS:
        if lo <= edge < hi:
            return label
    # Catch-all for the upper endpoint of the topmost bucket.
    if edge >= EDGE_BUCKETS[-1][1]:
        return EDGE_BUCKETS[-1][2]
    return EDGE_BUCKETS[0][2]


def _print_summary(rows: list[dict[str, object]], counters: dict[str, int]) -> None:
    """Print bucketed actual_yes_rate vs implied vs mid by edge band."""
    print()
    print("=== Alpha-source experiment summary ===")
    for k, v in counters.items():
        print(f"  {k:35} {v}")
    if not rows:
        print("  no rows emitted - nothing to bucket")
        return
    # Bucket -> (count, sum_implied, sum_mid_pct, sum_settled, sum_edge_abs)
    buckets: dict[str, dict[str, float]] = {
        label: {
            "count": 0.0, "sum_implied": 0.0, "sum_mid_pct": 0.0,
            "sum_settled": 0.0, "sum_edge_abs": 0.0,
        }
        for _, _, label in EDGE_BUCKETS
    }
    for r in rows:
        edge = float(r["edge_cents"])
        label = _bucket_label(edge)
        buckets[label]["count"] += 1
        buckets[label]["sum_implied"] += float(r["implied_prob"])
        buckets[label]["sum_mid_pct"] += float(r["mid_cents"]) / 100.0
        buckets[label]["sum_settled"] += float(r["settled_yes"])
        buckets[label]["sum_edge_abs"] += abs(edge)

    print()
    print(
        f"  {'edge bucket':12} {'n':>6} {'mean|edge|':>10} "
        f"{'mean_implied':>13} {'mean_mid_pct':>13} {'actual_yes':>11}"
    )
    for _, _, label in EDGE_BUCKETS:
        b = buckets[label]
        if b["count"] == 0:
            continue
        n = int(b["count"])
        mean_edge = b["sum_edge_abs"] / b["count"]
        mean_implied = b["sum_implied"] / b["count"]
        mean_mid = b["sum_mid_pct"] / b["count"]
        actual = b["sum_settled"] / b["count"]
        print(
            f"  {label:12} {n:>6d} {mean_edge:>10.2f} "
            f"{mean_implied:>13.4f} {mean_mid:>13.4f} {actual:>11.4f}"
        )

    # Headline metric: among rows where edge >= +2c, did YES rate
    # exceed the market mid? If so, the model found buy signals.
    positive_edge_rows = [r for r in rows if float(r["edge_cents"]) >= 2.0]
    negative_edge_rows = [r for r in rows if float(r["edge_cents"]) <= -2.0]
    for label, subset in (
        ("edge >= +2c", positive_edge_rows),
        ("edge <= -2c", negative_edge_rows),
    ):
        if not subset:
            continue
        n = len(subset)
        actual = sum(int(r["settled_yes"]) for r in subset) / n
        market = sum(float(r["mid_cents"]) for r in subset) / n / 100.0
        print()
        print(f"  {label} rows: {n}")
        print(f"    market mean mid_pct: {market:.4f}")
        print(f"    actual yes rate:     {actual:.4f}")
        print(f"    delta (actual-mid):  {actual - market:+.4f}")


def _write_csv(rows: list[dict[str, object]], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--start", required=True, help="Start date YYYY-MM-DD (UTC).")
    p.add_argument("--end", required=True, help="End date YYYY-MM-DD (UTC, inclusive).")
    p.add_argument(
        "--kalshi-db", type=Path, default=Path("data/kalshi_kxbtc.duckdb"),
        help="Path to KXBTC trades/markets DuckDB.",
    )
    p.add_argument(
        "--binance-db", type=Path, default=Path("data/binance.duckdb"),
        help="Path to Binance 1m kline DuckDB.",
    )
    p.add_argument(
        "--coinbase-db", type=Path, default=Path("data/coinbase.duckdb"),
        help="Path to Coinbase 1m kline DuckDB.",
    )
    p.add_argument(
        "--no-coinbase", action="store_true",
        help="Skip Coinbase even if the DB exists (single-source Binance run).",
    )
    p.add_argument(
        "--vol-lookback-minutes", type=int, default=30,
        help="Realized-vol lookback window in minutes (default 30).",
    )
    p.add_argument(
        "--min-vol-samples", type=int, default=10,
        help="Minimum number of 1m bars in the vol lookback (default 10).",
    )
    p.add_argument(
        "--output", type=Path, default=None,
        help="CSV output path (default data/experiments/alpha_source_<start>_<end>.csv).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    start_ms = _date_to_ms(args.start)
    end_ms = _date_to_ms(args.end, end_of_day=True)

    if not args.kalshi_db.is_file():
        print(f"ERROR: kalshi DB not found at {args.kalshi_db}", file=sys.stderr)
        return 2
    if not args.binance_db.is_file():
        print(f"ERROR: binance DB not found at {args.binance_db}", file=sys.stderr)
        return 2

    use_coinbase = not args.no_coinbase and args.coinbase_db.is_file()

    kalshi = duckdb.connect(str(args.kalshi_db), read_only=True)
    binance = open_binance_db(str(args.binance_db))
    coinbase = open_coinbase_db(str(args.coinbase_db)) if use_coinbase else None

    sources = [
        ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
    ]
    if coinbase is not None:
        sources.append(
            ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
        )

    try:
        rows, counters = _compute_rows(
            kalshi, sources,
            start_ms, end_ms,
            vol_lookback_minutes=args.vol_lookback_minutes,
            min_vol_samples=args.min_vol_samples,
        )
    finally:
        kalshi.close()
        binance.close()
        if coinbase is not None:
            coinbase.close()

    if args.output is None:
        args.output = Path(
            f"data/experiments/alpha_source_{args.start}_{args.end}.csv"
        )
    _write_csv(rows, args.output)
    print(f"Wrote {len(rows)} rows to {args.output}")
    _print_summary(rows, counters)
    return 0


if __name__ == "__main__":
    sys.exit(main())
