"""KXBTC historical backfill to DuckDB.

Pulls Kalshi trades for the KXBTC series across a date range and persists
them to a DuckDB table. Resumable: tracks per-ticker progress in a
checkpoint table so reruns skip already-fetched ranges.

Usage:
    uv run python scripts/backfill_kxbtc.py --months 18
    uv run python scripts/backfill_kxbtc.py --start 2024-11-01 --end 2025-01-31
    uv run python scripts/backfill_kxbtc.py --db data/backfill.duckdb --series KXBTC

DuckDB schema:
    trades(
        ticker TEXT,
        ts_ms BIGINT,
        price_cents INTEGER,
        count INTEGER,
        taker_side TEXT,
        PRIMARY KEY (ticker, ts_ms, price_cents, taker_side, count)
    )
    backfill_progress(
        ticker TEXT PRIMARY KEY,
        last_fetched_ms BIGINT,
        fetched_at TIMESTAMP
    )

The script does not actually run live Kalshi API calls in unit tests;
production usage requires a populated .env. The orchestration logic
(date chunking, ticker enumeration, checkpoint reads/writes) is tested
in tests/test_backfill_kxbtc.py against an in-memory DuckDB.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

from phantom.auth import KalshiSigner
from phantom.config import load
from phantom.kalshi.discovery import list_active_markets
from phantom.kalshi.historical import HistoricalRouter, Trade
from phantom.kalshi.rest import KalshiREST
from phantom.logging import configure_logging, get_logger

log = get_logger(__name__)


# ---- DuckDB schema ----

INIT_SQL = """
CREATE TABLE IF NOT EXISTS trades (
    ticker TEXT,
    ts_ms BIGINT,
    price_cents INTEGER,
    count INTEGER,
    taker_side TEXT,
    PRIMARY KEY (ticker, ts_ms, price_cents, taker_side, count)
);
CREATE TABLE IF NOT EXISTS backfill_progress (
    ticker TEXT PRIMARY KEY,
    last_fetched_ms BIGINT,
    fetched_at TIMESTAMP
);
"""


@dataclass(slots=True)
class BackfillRange:
    ticker: str
    start_ms: int
    end_ms: int


def open_duckdb(path: str | Path) -> duckdb.DuckDBPyConnection:
    """Open (or create) the DuckDB file and ensure the schema exists."""
    conn = duckdb.connect(str(path))
    conn.execute(INIT_SQL)
    return conn


def get_last_fetched_ms(conn: duckdb.DuckDBPyConnection, ticker: str) -> int | None:
    row = conn.execute(
        "SELECT last_fetched_ms FROM backfill_progress WHERE ticker = ?",
        [ticker],
    ).fetchone()
    return int(row[0]) if row else None


def upsert_progress(
    conn: duckdb.DuckDBPyConnection, ticker: str, last_fetched_ms: int
) -> None:
    conn.execute(
        """
        INSERT INTO backfill_progress (ticker, last_fetched_ms, fetched_at)
        VALUES (?, ?, NOW())
        ON CONFLICT (ticker) DO UPDATE SET
            last_fetched_ms = EXCLUDED.last_fetched_ms,
            fetched_at = NOW()
        """,
        [ticker, last_fetched_ms],
    )


def insert_trades(
    conn: duckdb.DuckDBPyConnection, trades: list[Trade]
) -> int:
    """Insert a batch of trades, ignoring duplicates via ON CONFLICT.

    Returns the number of rows actually inserted (excluding conflicts).
    """
    if not trades:
        return 0
    rows = [
        (t.ticker, t.ts_ms, t.price_cents, t.count, t.taker_side)
        for t in trades
    ]
    before = conn.execute("SELECT count(*) FROM trades").fetchone()[0]
    conn.executemany(
        """
        INSERT INTO trades (ticker, ts_ms, price_cents, count, taker_side)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        rows,
    )
    after = conn.execute("SELECT count(*) FROM trades").fetchone()[0]
    return int(after - before)


def plan_chunks(
    ticker: str,
    start_ms: int,
    end_ms: int,
    *,
    chunk_seconds: int = 86400,
    last_fetched_ms: int | None = None,
) -> list[BackfillRange]:
    """Split [start_ms, end_ms] into day-sized BackfillRange chunks for `ticker`.

    Skips any chunk fully before `last_fetched_ms` (resume support).
    """
    if start_ms >= end_ms:
        return []

    resume_floor = last_fetched_ms if last_fetched_ms is not None else 0
    effective_start = max(start_ms, resume_floor)
    if effective_start >= end_ms:
        return []

    chunk_ms = chunk_seconds * 1000
    out: list[BackfillRange] = []
    cursor = effective_start
    while cursor < end_ms:
        chunk_end = min(cursor + chunk_ms - 1, end_ms)
        out.append(BackfillRange(ticker=ticker, start_ms=cursor, end_ms=chunk_end))
        cursor = chunk_end + 1
    return out


async def backfill_one_ticker(
    router: HistoricalRouter,
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    start_ms: int,
    end_ms: int,
    *,
    chunk_seconds: int = 86400,
) -> int:
    """Backfill all trades for a single ticker into DuckDB. Returns inserted rows."""
    last_ms = get_last_fetched_ms(conn, ticker)
    chunks = plan_chunks(
        ticker, start_ms, end_ms,
        chunk_seconds=chunk_seconds, last_fetched_ms=last_ms,
    )
    if not chunks:
        log.info("backfill_skip_ticker", ticker=ticker, reason="already up to date")
        return 0

    inserted_total = 0
    for chunk in chunks:
        trades = await router.get_trades(chunk.ticker, chunk.start_ms, chunk.end_ms)
        n = insert_trades(conn, trades)
        inserted_total += n
        upsert_progress(conn, ticker, chunk.end_ms)
        log.info(
            "backfill_chunk",
            ticker=ticker,
            start_ms=chunk.start_ms, end_ms=chunk.end_ms,
            trades_fetched=len(trades), trades_inserted=n,
        )
    return inserted_total


async def backfill_series(
    rest: KalshiREST,
    db_path: Path,
    *,
    series_ticker: str,
    months: int,
    start_iso: str | None = None,
    end_iso: str | None = None,
) -> int:
    """Backfill every active market in `series_ticker` over the given range."""
    if end_iso:
        end_dt = datetime.fromisoformat(end_iso).replace(tzinfo=UTC)
    else:
        end_dt = datetime.now(UTC)
    if start_iso:
        start_dt = datetime.fromisoformat(start_iso).replace(tzinfo=UTC)
    else:
        start_dt = end_dt - timedelta(days=months * 30)

    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)

    conn = open_duckdb(db_path)
    router = HistoricalRouter(rest)
    candidates = await list_active_markets(rest, series_ticker=series_ticker, limit=200)
    log.info(
        "backfill_start",
        series=series_ticker, tickers=len(candidates),
        start_ms=start_ms, end_ms=end_ms,
    )

    total_inserted = 0
    for cand in candidates:
        n = await backfill_one_ticker(
            router, conn, cand.ticker, start_ms, end_ms,
        )
        total_inserted += n
    conn.close()
    log.info("backfill_done", inserted=total_inserted)
    return total_inserted


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--series", default="KXBTC", help="Series ticker (default KXBTC)")
    p.add_argument("--months", type=int, default=18, help="Lookback months (default 18)")
    p.add_argument("--start", help="ISO start date (overrides --months)")
    p.add_argument("--end", help="ISO end date (default: now)")
    p.add_argument(
        "--db",
        default="data/backfill.duckdb",
        help="Path to DuckDB file (default data/backfill.duckdb)",
    )
    return p.parse_args(argv)


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = load()
    configure_logging(level=settings.log_level)
    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    async with KalshiREST(settings.rest_base, signer) as rest:
        inserted = await backfill_series(
            rest, db_path,
            series_ticker=args.series,
            months=args.months,
            start_iso=args.start,
            end_iso=args.end,
        )
    print(f"Inserted {inserted} trades into {db_path}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
