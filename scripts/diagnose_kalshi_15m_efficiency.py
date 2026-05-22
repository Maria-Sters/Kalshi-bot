"""Kalshi KXBTC15M market-efficiency calibration (read-only).

The latency/lag thesis needs the Kalshi book to be slow or mispriced. This
diagnostic ignores latency and asks the cleaner, decisive question: do trades
at price P cents actually settle YES ~P% of the time? If the actual settlement
rate tracks the traded price across the whole curve, the market is calibrated /
efficient and there is no lag edge to capture.

Resolution truth = consensus (Binance + Coinbase) 1-minute close at the
settlement minute vs. the market strike. This is a PROXY for the true
60-second-BRTI-average settlement: reliable in the extremes, noisier near 50c.
Crucially the Kalshi traded price is independent of this external feed, so the
calibration comparison is NOT circular (unlike a model-implied-vs-market test
that draws the model's inputs from the same feed).

Verdict from the May 2-15 data: actual YES rate tracks traded price within
~1-3 points across all deciles, stable across an in/out-of-sample split -> the
15M market is efficient; no lag edge survives fees + spread.

Run (read-only against the local DuckDBs):
    uv run python scripts/diagnose_kalshi_15m_efficiency.py
    uv run python scripts/diagnose_kalshi_15m_efficiency.py --split-halves
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb


def build_resolution(con: duckdb.DuckDBPyConnection) -> tuple[int, int, float]:
    """Create a temp ``res(ticker, close_time_ms, settled_yes)`` table.

    ``settled_yes = 1`` iff the consensus (mean of available Binance/Coinbase
    1m closes at the settlement minute) exceeds the market strike. Markets
    whose settlement minute has no external bar resolve to NULL (excluded).

    Returns ``(n_markets, n_resolved, base_yes_rate)``.
    """
    con.execute(
        """
        CREATE TEMP TABLE res AS
        WITH bx AS (
            SELECT open_ms, close_price FROM b.klines
            WHERE symbol = 'BTCUSDT' AND interval = '1m'
        ),
        cx AS (
            SELECT open_ms, close_price FROM c.klines
            WHERE symbol = 'BTC-USD' AND interval = '1m'
        )
        SELECT
            m.ticker,
            m.close_time_ms,
            CASE
                WHEN bx.close_price IS NULL AND cx.close_price IS NULL THEN NULL
                WHEN (
                    (COALESCE(bx.close_price, 0) + COALESCE(cx.close_price, 0))
                    / ((CASE WHEN bx.close_price IS NOT NULL THEN 1 ELSE 0 END)
                       + (CASE WHEN cx.close_price IS NOT NULL THEN 1 ELSE 0 END))
                ) > m.strike_usd THEN 1
                ELSE 0
            END AS settled_yes
        FROM k.markets m
        LEFT JOIN bx ON bx.open_ms = m.close_time_ms - 60000
        LEFT JOIN cx ON cx.open_ms = m.close_time_ms - 60000
        """
    )
    n_markets, n_resolved = con.execute(
        "SELECT count(*), count(settled_yes) FROM res"
    ).fetchone()
    base = con.execute(
        "SELECT avg(settled_yes) FROM res WHERE settled_yes IS NOT NULL"
    ).fetchone()[0]
    return n_markets, n_resolved, float(base or 0.0)


def calibration(
    con: duckdb.DuckDBPyConnection,
    *,
    min_s2c_ms: int,
    max_s2c_ms: int,
    ts_lo: int | None = None,
    ts_hi: int | None = None,
) -> list[tuple[int, int, float, float]]:
    """Return ``[(band_lo_cents, n, mean_price_frac, actual_yes_rate), ...]`` by decile."""
    cond = "1=1"
    if ts_lo is not None:
        cond += f" AND t.ts_ms >= {ts_lo}"
    if ts_hi is not None:
        cond += f" AND t.ts_ms < {ts_hi}"
    return con.execute(
        f"""
        SELECT bucket * 10 AS band_lo, count(*) AS n,
               avg(price_cents) / 100.0 AS mkt, avg(settled_yes) AS yr
        FROM (
            SELECT least(9, t.price_cents / 10)::INT AS bucket,
                   t.price_cents, r.settled_yes
            FROM k.trades t
            JOIN res r ON t.ticker = r.ticker
            WHERE r.settled_yes IS NOT NULL AND {cond}
              AND (r.close_time_ms - t.ts_ms) BETWEEN {min_s2c_ms} AND {max_s2c_ms}
        )
        GROUP BY bucket ORDER BY bucket
        """
    ).fetchall()


def print_table(label: str, rows: list[tuple[int, int, float, float]]) -> None:
    """Pretty-print one calibration block: price band -> actual YES rate + gap."""
    total = sum(n for _, n, _, _ in rows)
    print(f"\n=== {label}  (n={total:,} trades) ===")
    print(f"  {'band':9} {'n':>10} {'mkt_price':>10} {'actual_yes':>11} {'gap':>9}")
    for band_lo, n, mkt, yr in rows:
        band = f"{band_lo}-{band_lo + 9}"
        print(f"  {band:9} {n:>10,} {mkt:>10.3f} {yr:>11.3f} {yr - mkt:>+9.3f}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Kalshi KXBTC15M efficiency calibration.")
    p.add_argument("--db", type=Path, default=Path("data/kxbtc15m_v2.duckdb"))
    p.add_argument("--binance-db", type=Path, default=Path("data/binance.duckdb"))
    p.add_argument("--coinbase-db", type=Path, default=Path("data/coinbase.duckdb"))
    p.add_argument(
        "--min-seconds-to-close", type=int, default=60,
        help="Exclude trades inside this many seconds of close (default 60).",
    )
    p.add_argument(
        "--max-seconds-to-close", type=int, default=840,
        help="Exclude trades earlier than this before close (default 840).",
    )
    p.add_argument(
        "--split-halves", action="store_true",
        help="Also print calibration split at the data midpoint (in/out-of-sample).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    for path in (args.db, args.binance_db, args.coinbase_db):
        if not path.is_file():
            print(f"ERROR: DB not found at {path}", file=sys.stderr)
            return 2

    con = duckdb.connect()
    con.execute(f"ATTACH '{args.db.as_posix()}' AS k (READ_ONLY)")
    con.execute(f"ATTACH '{args.binance_db.as_posix()}' AS b (READ_ONLY)")
    con.execute(f"ATTACH '{args.coinbase_db.as_posix()}' AS c (READ_ONLY)")

    n_markets, n_resolved, base = build_resolution(con)
    print(f"markets={n_markets}  resolved(proxy)={n_resolved}  base YES rate={base:.3f}")
    print(
        "NOTE: settlement is a Binance/Coinbase 1m-close PROXY for the true "
        "60s-BRTI average - reliable in the extremes, noisier near 50c."
    )

    lo_ms = args.min_seconds_to_close * 1000
    hi_ms = args.max_seconds_to_close * 1000
    win = f"{args.min_seconds_to_close}-{args.max_seconds_to_close}s to close"
    print_table(f"ALL trades ({win})", calibration(con, min_s2c_ms=lo_ms, max_s2c_ms=hi_ms))

    if args.split_halves:
        lo, hi = con.execute("SELECT min(ts_ms), max(ts_ms) FROM k.trades").fetchone()
        mid = (lo + hi) // 2
        print_table(
            f"First half ({win})",
            calibration(con, min_s2c_ms=lo_ms, max_s2c_ms=hi_ms, ts_hi=mid),
        )
        print_table(
            f"Second half ({win}) [out-of-sample]",
            calibration(con, min_s2c_ms=lo_ms, max_s2c_ms=hi_ms, ts_lo=mid),
        )

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
