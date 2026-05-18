"""Orderbook-based arbitrage probe (Sprint 5 Day 7 follow-up).

The v1 arb probe (`scripts/probe_arbitrage.py`, commit `af84a50`)
worked from trade prints only and found no clean signal. The Day 6
Step A pilot (commit `bvyhp040b` task) banked ~1.8M orderbook_delta
frames at `data/orderbook/date=*/market=*/part-*.parquet`. This
probe replays each market's full delta stream via the orderbook
reconstructor and looks for actual book-level arb signals:

  1. **Crossed-book arb:** yes_bid + no_bid > 100 → guaranteed profit
     of (yes_bid + no_bid - 100) per pair purchased.

  2. **Wide-spread / tight-spread distribution:** the gap
     (100 - yes_bid - no_bid) is the market makers' margin.
     A narrow distribution means a sticky inefficiency.

  3. **Mid-price + depth at every tick:** for downstream
     arb-detection strategy work, we want to know how often the
     book is fully populated (both sides have ≥1 level) so the
     strategy can fail-fast on incomplete books.

Outputs aggregate stats per market and a global summary; no Parquet
or DuckDB writes — read-only probe.

Usage:
    uv run python scripts/probe_arbitrage_v2.py
    uv run python scripts/probe_arbitrage_v2.py --date 2026-05-18
    uv run python scripts/probe_arbitrage_v2.py --root data/orderbook
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow.parquet as pq

from phantom.backtest.orderbook import Orderbook


@dataclass(slots=True)
class MarketStats:
    """Aggregate stats for one market's full delta replay."""
    ticker: str
    n_events: int = 0
    n_snapshots: int = 0
    n_deltas: int = 0
    n_malformed: int = 0

    # How often was each kind of book state observed (at every event)?
    n_with_both_sides: int = 0
    n_yes_only: int = 0
    n_no_only: int = 0
    n_empty: int = 0

    # Arb signal: yes_bid + no_bid > 100
    n_crossed: int = 0
    max_crossed_cents: int = 0
    crossed_cents_histogram: dict[int, int] = field(default_factory=lambda: defaultdict(int))

    # Spread distribution (100 - yes_bid - no_bid) when both sides present
    spread_histogram: dict[int, int] = field(default_factory=lambda: defaultdict(int))

    # Time spent crossed (sum of event-to-next-event intervals while crossed)
    time_crossed_ms: int = 0


def _pick_dominant_conn(files: list[Path]) -> str | None:
    """Return the conn_id with the most rows across all parquet files.

    Multi-conn replay correction: the pool runs N parallel connections
    per market for redundancy. Each conn SEES THE SAME Kalshi events
    and emits its own copy. L2 dedupe in the pool key=(market, seq)
    only catches duplicates within the 50k-entry FIFO cache window;
    beyond that, different conns' copies of the same event get
    accepted multiple times under different conn_id+seq labels.

    For reconstruction, applying the same delta N times inflates
    level quantities by a factor of N and produces phantom crossed
    books. The safe approach is to replay one connection's stream
    only — each conn's own view is internally consistent.

    We pick the conn with the most accepted frames as the
    longest-lived / most-complete view. Returns None if no rows.
    """
    counts: dict[str, int] = defaultdict(int)
    for f in files:
        table = pq.read_table(f, columns=["conn_id"])
        for c in table.column("conn_id").to_pylist():
            counts[c] += 1
    if not counts:
        return None
    return max(counts.items(), key=lambda x: x[1])[0]


def _process_market(ticker: str, files: list[Path]) -> MarketStats:
    stats = MarketStats(ticker=ticker)
    book = Orderbook()
    last_ts_ms: int | None = None
    last_was_crossed = False

    dominant = _pick_dominant_conn(files)
    if dominant is None:
        return stats

    for f in sorted(files):
        table = pq.read_table(f)
        frame_types = table.column("frame_type").to_pylist()
        payloads = table.column("payload_json").to_pylist()
        recorded_at = table.column("recorded_at_ms").to_pylist()
        conns = table.column("conn_id").to_pylist()

        for ft, payload_str, rec_ms, conn_id in zip(
            frame_types, payloads, recorded_at, conns, strict=True,
        ):
            # Multi-conn replay correction: keep only one conn's stream.
            if conn_id != dominant:
                continue
            stats.n_events += 1
            try:
                payload = json.loads(payload_str)
            except json.JSONDecodeError:
                stats.n_malformed += 1
                continue
            msg = payload.get("msg") if isinstance(payload, dict) else None
            if not isinstance(msg, dict):
                stats.n_malformed += 1
                continue

            if ft == "orderbook_snapshot":
                book.apply_snapshot(msg)
                stats.n_snapshots += 1
            elif ft == "orderbook_delta":
                ok = book.apply_delta_msg(msg)
                if not ok:
                    stats.n_malformed += 1
                    continue
                stats.n_deltas += 1
            else:
                continue

            # Per-event state classification
            yb = book.yes_bid
            nb = book.no_bid
            if yb is not None and nb is not None:
                stats.n_with_both_sides += 1
                spread = 100 - yb - nb
                stats.spread_histogram[spread] += 1
                crossed = yb + nb - 100
                if crossed > 0:
                    stats.n_crossed += 1
                    stats.crossed_cents_histogram[crossed] += 1
                    if crossed > stats.max_crossed_cents:
                        stats.max_crossed_cents = crossed
                is_crossed_now = crossed > 0
            elif yb is not None:
                stats.n_yes_only += 1
                is_crossed_now = False
            elif nb is not None:
                stats.n_no_only += 1
                is_crossed_now = False
            else:
                stats.n_empty += 1
                is_crossed_now = False

            # Accumulate time-in-crossed (rough — gap between consecutive events)
            if last_ts_ms is not None and last_was_crossed:
                stats.time_crossed_ms += max(0, rec_ms - last_ts_ms)
            last_ts_ms = rec_ms
            last_was_crossed = is_crossed_now

    return stats


def _print_market(stats: MarketStats) -> None:
    def pct(x: int) -> str:
        if not stats.n_events:
            return "  N/A"
        return f"{100 * x / stats.n_events:5.1f}%"

    print(f"\n  {stats.ticker}")
    print(f"    events:     {stats.n_events:>8,}  (snap={stats.n_snapshots}  "
          f"delta={stats.n_deltas:,}  malformed={stats.n_malformed})")
    print(f"    state:      both={pct(stats.n_with_both_sides)}  "
          f"yes_only={pct(stats.n_yes_only)}  "
          f"no_only={pct(stats.n_no_only)}  "
          f"empty={pct(stats.n_empty)}")
    print(f"    crossed:    {stats.n_crossed:,} events  "
          f"max={stats.max_crossed_cents}c  "
          f"time={stats.time_crossed_ms / 1000:.1f}s")
    if stats.crossed_cents_histogram:
        top = sorted(stats.crossed_cents_histogram.items())
        print("    crossed_hist: " + "  ".join(
            f"{c}c:{n}" for c, n in top[:10]
        ))
    if stats.spread_histogram:
        # 5 most common spreads
        top_spreads = sorted(
            stats.spread_histogram.items(),
            key=lambda x: -x[1],
        )[:5]
        print("    spread_top5: " + "  ".join(
            f"{c}c:{n:,}" for c, n in top_spreads
        ))


def _summarize(all_stats: list[MarketStats]) -> None:
    total_events = sum(s.n_events for s in all_stats)
    total_crossed = sum(s.n_crossed for s in all_stats)
    total_crossed_ms = sum(s.time_crossed_ms for s in all_stats)
    n_markets_with_arb = sum(1 for s in all_stats if s.n_crossed > 0)
    max_arb = max((s.max_crossed_cents for s in all_stats), default=0)

    print("\n=== GLOBAL SUMMARY ===")
    print(f"  markets:          {len(all_stats)}")
    print(f"  total events:     {total_events:,}")
    print(f"  crossed events:   {total_crossed:,}  "
          f"({100 * total_crossed / max(total_events, 1):.4f}% of events)")
    print(f"  markets w/ arb:   {n_markets_with_arb}/{len(all_stats)}")
    print(f"  total time crossed: {total_crossed_ms / 1000:.1f}s")
    print(f"  max crossed cents: {max_arb}")

    # Aggregate spread distribution
    spread_hist: dict[int, int] = defaultdict(int)
    for s in all_stats:
        for k, v in s.spread_histogram.items():
            spread_hist[k] += v
    if spread_hist:
        top10 = sorted(spread_hist.items(), key=lambda x: -x[1])[:10]
        print("\n  top-10 spreads (cents : event count):")
        for c, n in top10:
            print(f"    {c:>4}c : {n:>10,}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--root", type=Path, default=Path("data/orderbook"),
        help="Recorder output root (default data/orderbook)",
    )
    p.add_argument(
        "--date", default=None,
        help="Restrict to one date=YYYY-MM-DD partition (default: all dates)",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.root.is_dir():
        print(f"ERROR: root not found: {args.root}", file=sys.stderr)
        return 2

    if args.date:
        date_dirs = [args.root / f"date={args.date}"]
        if not date_dirs[0].is_dir():
            print(f"ERROR: date dir not found: {date_dirs[0]}", file=sys.stderr)
            return 2
    else:
        date_dirs = sorted(args.root.glob("date=*"))

    all_stats: list[MarketStats] = []
    for date_dir in date_dirs:
        print(f"=== {date_dir.name} ===")
        for market_dir in sorted(date_dir.iterdir()):
            if not market_dir.is_dir():
                continue
            ticker = market_dir.name.removeprefix("market=")
            files = sorted(market_dir.glob("*.parquet"))
            if not files:
                continue
            stats = _process_market(ticker, files)
            _print_market(stats)
            all_stats.append(stats)

    _summarize(all_stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
