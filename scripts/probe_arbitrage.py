"""Sprint 5 Step A — trade-pattern arbitrage probe on v2 KXBTC15M data.

The v2 dataset captures executed trades only (no orderbook depth). This probe
identifies whether trade-pattern signals — without real bid/ask snapshots —
contain exploitable arbitrage opportunities. Outputs four diagnostics:

  D1. Trade-price gap distribution per market.
      Looks for >5c jumps between consecutive trades that suggest temporary
      book holes. If common, trade-level scalping has signal. If rare,
      we need real orderbook data.

  D2. First-N-seconds taker_side imbalance vs resolution.
      Are markets where the first 60s show >70% YES-taker volume more
      likely to resolve YES? If yes, early-window order flow is a
      directional signal.

  D3. Cross-event resolution propagation.
      KXBTC15M markets chain: the 0845 market's floor_strike is the
      BRTI 1-min-avg at 0830, which is ALSO the close of the 0830
      market. So when 0830 resolves YES (BTC > 0830's strike at close),
      we know BTC at 0845's open is above 0830's strike. Does the 0845
      market systematically over/underprice given that information?

  D4. Trade-cluster density: are there temporal gaps in the trade stream
      where a quote could go stale and be picked off?

This script is READ-ONLY. Output goes to stdout. No DB writes, no API calls.
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb


def main() -> int:
    db_path = Path("data/kxbtc15m_v2.duckdb")
    if not db_path.is_file():
        print(f"ERROR: {db_path} not found", file=sys.stderr)
        return 1

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        # Build a per-market view: ticker, close_time_ms, resolution-driven
        # 'inferred_resolution' (we don't have the field in markets table;
        # derive from BRTI relationship if needed). For Step A we focus on
        # patterns within and across markets that DON'T need the explicit
        # resolution field — we use the ticker's chain position.
        market_count = conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
        trade_count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        print(f"=== v2 dataset: {market_count} markets, {trade_count:,} trades ===")
        print()

        _diagnostic_1_price_gaps(conn)
        print()
        _diagnostic_2_taker_imbalance_vs_resolution(conn)
        print()
        _diagnostic_3_cross_event_chain(conn)
        print()
        _diagnostic_4_temporal_gaps(conn)
    finally:
        conn.close()
    return 0


def _diagnostic_1_price_gaps(conn: duckdb.DuckDBPyConnection) -> None:
    """D1: distribution of price gaps between consecutive trades per market."""
    print("--- D1: Trade-price gap distribution (consecutive trades, abs diff) ---")
    # For each ticker, compute |price_cents[i+1] - price_cents[i]| pairs.
    # DuckDB's window functions make this clean.
    rows = conn.execute(
        """
        WITH ordered AS (
            SELECT
                ticker,
                ts_ms,
                price_cents,
                LAG(price_cents) OVER (
                    PARTITION BY ticker ORDER BY ts_ms, price_cents
                ) AS prev_price
            FROM trades
        ),
        gaps AS (
            SELECT
                ticker,
                ABS(price_cents - prev_price) AS gap
            FROM ordered
            WHERE prev_price IS NOT NULL
        )
        SELECT
            COUNT(*) AS n,
            AVG(gap) AS mean_gap,
            MEDIAN(gap) AS median_gap,
            QUANTILE(gap, 0.95) AS p95_gap,
            QUANTILE(gap, 0.99) AS p99_gap,
            MAX(gap) AS max_gap,
            SUM(CASE WHEN gap >= 5 THEN 1 ELSE 0 END) AS ge5c,
            SUM(CASE WHEN gap >= 10 THEN 1 ELSE 0 END) AS ge10c,
            SUM(CASE WHEN gap >= 20 THEN 1 ELSE 0 END) AS ge20c
        FROM gaps
        """
    ).fetchone()
    n, mean_g, med_g, p95, p99, max_g, ge5, ge10, ge20 = rows
    print(f"  total adjacent-trade gaps: {n:,}")
    print(f"  mean gap:    {mean_g:.3f}c")
    print(f"  median gap:  {med_g:.1f}c")
    print(f"  p95 gap:     {p95:.1f}c")
    print(f"  p99 gap:     {p99:.1f}c")
    print(f"  max gap:     {max_g}c")
    print(f"  gaps >=  5c: {ge5:,}  ({ge5*100/max(n,1):.2f}% of pairs)")
    print(f"  gaps >= 10c: {ge10:,}  ({ge10*100/max(n,1):.2f}% of pairs)")
    print(f"  gaps >= 20c: {ge20:,}  ({ge20*100/max(n,1):.2f}% of pairs)")
    print()

    # How many markets have AT LEAST one >=10c gap?
    markets_with_gap = conn.execute(
        """
        WITH ordered AS (
            SELECT
                ticker,
                ABS(
                    price_cents - LAG(price_cents) OVER (
                        PARTITION BY ticker ORDER BY ts_ms, price_cents
                    )
                ) AS gap
            FROM trades
        )
        SELECT COUNT(DISTINCT ticker)
        FROM ordered
        WHERE gap >= 10
        """
    ).fetchone()[0]
    total_markets = conn.execute("SELECT COUNT(DISTINCT ticker) FROM trades").fetchone()[0]
    print(f"  markets with >=1 gap >=10c: {markets_with_gap}/{total_markets} "
          f"({markets_with_gap*100/max(total_markets,1):.1f}%)")


def _diagnostic_2_taker_imbalance_vs_resolution(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """D2: first-60s YES-taker fraction vs market 'resolution' inferred from
    the next market's anchor (since the next market's floor_strike IS the
    BRTI close of this one).

    Construction:
      - For each market M with close_time T, the NEXT market in the same
        15-min cadence has close_time T+900s and floor_strike = BRTI@T.
      - That floor_strike at the next market tells us BRTI@T.
      - If BRTI@T > M.floor_strike, then M resolved YES (BTC went up over
        the prior 15-min window) — match against M's own resolution.

    For Step A we approximate: look at the next-market's floor_strike vs
    M's floor_strike to infer M's resolution. Then compare to first-60s
    YES-taker fraction.
    """
    print("--- D2: First-60s YES-taker imbalance vs inferred resolution ---")
    # Build the (M, next_M, inferred_resolution) view first.
    inferred = conn.execute(
        """
        WITH chain AS (
            SELECT
                m.ticker,
                m.strike_usd AS this_strike,
                m.close_time_ms AS this_close,
                LEAD(m.strike_usd) OVER (ORDER BY m.close_time_ms) AS next_strike,
                LEAD(m.close_time_ms) OVER (ORDER BY m.close_time_ms) AS next_close
            FROM markets m
            WHERE m.series = 'KXBTC15M'
        )
        SELECT ticker, this_close, this_strike, next_close, next_strike
        FROM chain
        WHERE next_close = this_close + 900000  -- exactly 15 min apart
          AND next_strike IS NOT NULL
        """
    ).fetchall()
    if not inferred:
        print("  no consecutive-market chains found")
        return

    # For each chained market, count first-60s YES vs NO taker trades.
    yes_taker_buckets = {"strong_yes": 0, "strong_no": 0, "neutral": 0}
    inferred_resolution_correct = 0
    inferred_resolution_total = 0
    strong_yes_inferred_yes = 0
    strong_yes_total = 0
    strong_no_inferred_no = 0
    strong_no_total = 0

    for ticker, this_close, this_strike, _next_close, next_strike in inferred:
        open_ms = this_close - 900_000
        # First 60s window after open
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN taker_side = 'yes' THEN count ELSE 0 END) AS yes_volume,
                SUM(CASE WHEN taker_side = 'no'  THEN count ELSE 0 END) AS no_volume
            FROM trades
            WHERE ticker = ?
              AND ts_ms >= ?
              AND ts_ms < ?
            """,
            [ticker, open_ms, open_ms + 60_000],
        ).fetchone()
        yes_v, no_v = row[0] or 0, row[1] or 0
        total = yes_v + no_v
        if total < 5:
            continue  # too sparse for a signal
        yes_frac = yes_v / total
        # Inferred resolution: next market's strike > this market's strike
        # means BTC went UP -> this market resolved YES.
        inferred_yes = next_strike > this_strike
        inferred_resolution_total += 1

        if yes_frac >= 0.70:
            yes_taker_buckets["strong_yes"] += 1
            strong_yes_total += 1
            if inferred_yes:
                strong_yes_inferred_yes += 1
                inferred_resolution_correct += 1
        elif yes_frac <= 0.30:
            yes_taker_buckets["strong_no"] += 1
            strong_no_total += 1
            if not inferred_yes:
                strong_no_inferred_no += 1
                inferred_resolution_correct += 1
        else:
            yes_taker_buckets["neutral"] += 1

    print(f"  markets with >=5 trades in first 60s: {inferred_resolution_total}")
    print("  first-60s taker buckets:")
    print(f"    strong YES (>=70%): {yes_taker_buckets['strong_yes']}")
    print(f"    strong NO  (<=30%): {yes_taker_buckets['strong_no']}")
    print(f"    neutral:            {yes_taker_buckets['neutral']}")
    if strong_yes_total:
        print(f"  strong-YES taker imbalance -> inferred-YES resolution: "
              f"{strong_yes_inferred_yes}/{strong_yes_total} = "
              f"{strong_yes_inferred_yes*100/strong_yes_total:.1f}%")
    if strong_no_total:
        print(f"  strong-NO  taker imbalance -> inferred-NO  resolution: "
              f"{strong_no_inferred_no}/{strong_no_total} = "
              f"{strong_no_inferred_no*100/strong_no_total:.1f}%")
    # Random baseline = 50%. Above 55% = signal.


def _diagnostic_3_cross_event_chain(conn: duckdb.DuckDBPyConnection) -> None:
    """D3: cross-event chain mispricing.

    Setup: KXBTC15M-...-0830 closes at T0; KXBTC15M-...-0845's anchor is
    BRTI at T0 (= 0830's close). So 0845's floor_strike IS what BRTI was
    at the moment 0830 closed. This tells us 0830's resolution.

    If at 0845's open the market opens at e.g. yes_mid=70 but 0830 just
    resolved YES with BTC drifting upward at a known rate, is there a
    systematic mispricing in early-window 0845 quotes?
    """
    print("--- D3: Cross-event mispricing (early-window 0845 vs known 0830 outcome) ---")
    inferred = conn.execute(
        """
        WITH chain AS (
            SELECT
                m.ticker,
                m.strike_usd AS this_strike,
                m.close_time_ms AS this_close,
                LEAD(m.strike_usd) OVER (ORDER BY m.close_time_ms) AS next_strike,
                LEAD(m.close_time_ms) OVER (ORDER BY m.close_time_ms) AS next_close,
                LEAD(m.ticker) OVER (ORDER BY m.close_time_ms) AS next_ticker
            FROM markets m
            WHERE m.series = 'KXBTC15M'
        )
        SELECT ticker, this_close, this_strike, next_ticker, next_close, next_strike
        FROM chain
        WHERE next_close = this_close + 900000
          AND next_strike IS NOT NULL
        """
    ).fetchall()
    if not inferred:
        print("  no chains")
        return

    drifts: list[tuple[float, int]] = []  # (drift_pct, first_60s_yes_mid)
    for _, this_close, this_strike, next_ticker, _, next_strike in inferred:
        # BTC drift from 0830's strike (= prior anchor) to 0830's close (= 0845's anchor)
        if this_strike <= 0:
            continue
        drift_pct = (next_strike - this_strike) / this_strike

        # 0845's first-60s mean yes_price (= market's initial view)
        next_open = this_close  # the next market opens when this one closes
        row = conn.execute(
            """
            SELECT AVG(price_cents) AS mid
            FROM trades
            WHERE ticker = ?
              AND ts_ms >= ?
              AND ts_ms < ?
            """,
            [next_ticker, next_open, next_open + 60_000],
        ).fetchone()
        mid = row[0]
        if mid is None:
            continue
        drifts.append((drift_pct, int(mid)))

    if not drifts:
        print("  no usable pairs")
        return

    # Bucket by drift sign + magnitude
    up_strong = [(d, m) for d, m in drifts if d > 0.001]    # BTC up >0.1% over prior 15 min
    up_mild = [(d, m) for d, m in drifts if 0 < d <= 0.001]
    down_mild = [(d, m) for d, m in drifts if -0.001 <= d < 0]
    down_strong = [(d, m) for d, m in drifts if d < -0.001]

    print(f"  total chained markets analyzed: {len(drifts)}")
    print("  Prior-15-min BTC drift -> first-60s yes_mid of next market:")
    for label, bucket in [
        ("strong up   (drift > +0.1%)", up_strong),
        ("mild up     (0 < drift <= +0.1%)", up_mild),
        ("mild down   (-0.1% <= drift < 0)", down_mild),
        ("strong down (drift < -0.1%)", down_strong),
    ]:
        if bucket:
            mids = [m for _, m in bucket]
            print(f"    {label:35s}  n={len(bucket):4d}  "
                  f"yes_mid min/med/max = "
                  f"{min(mids)}/{sorted(mids)[len(mids)//2]}/{max(mids)}")
    # Question this answers: does the market open at >50c yes_mid when BTC
    # just drifted strongly UP (suggesting it'll keep going up)? Or does
    # it open at 50c neutrally, indicating room to buy YES for arb?


def _diagnostic_4_temporal_gaps(conn: duckdb.DuckDBPyConnection) -> None:
    """D4: temporal gaps in trade stream. Long gaps = potential stale quotes."""
    print("--- D4: Temporal gaps between consecutive trades (per market) ---")
    rows = conn.execute(
        """
        WITH ordered AS (
            SELECT
                ticker,
                ts_ms,
                LAG(ts_ms) OVER (PARTITION BY ticker ORDER BY ts_ms) AS prev_ts
            FROM trades
        ),
        gaps AS (
            SELECT
                ticker,
                (ts_ms - prev_ts) AS gap_ms
            FROM ordered
            WHERE prev_ts IS NOT NULL
        )
        SELECT
            COUNT(*) AS n,
            AVG(gap_ms) AS mean_ms,
            MEDIAN(gap_ms) AS median_ms,
            QUANTILE(gap_ms, 0.95) AS p95_ms,
            QUANTILE(gap_ms, 0.99) AS p99_ms,
            MAX(gap_ms) AS max_ms,
            SUM(CASE WHEN gap_ms >= 1000  THEN 1 ELSE 0 END) AS ge1s,
            SUM(CASE WHEN gap_ms >= 5000  THEN 1 ELSE 0 END) AS ge5s,
            SUM(CASE WHEN gap_ms >= 30000 THEN 1 ELSE 0 END) AS ge30s
        FROM gaps
        """
    ).fetchone()
    n, mean_ms, med_ms, p95_ms, p99_ms, max_ms, ge1, ge5, ge30 = rows
    print(f"  adjacent-trade time gaps: {n:,}")
    print(f"  mean:                {mean_ms:.1f}ms")
    print(f"  median:              {med_ms:.1f}ms")
    print(f"  p95:                 {p95_ms:.0f}ms")
    print(f"  p99:                 {p99_ms:.0f}ms")
    print(f"  max:                 {max_ms:,}ms  ({max_ms/1000:.1f}s)")
    print(f"  gaps >= 1s:          {ge1:,}  ({ge1*100/max(n,1):.2f}%)")
    print(f"  gaps >= 5s:          {ge5:,}  ({ge5*100/max(n,1):.2f}%)")
    print(f"  gaps >= 30s:         {ge30:,}  ({ge30*100/max(n,1):.2f}%)")


if __name__ == "__main__":
    sys.exit(main())
