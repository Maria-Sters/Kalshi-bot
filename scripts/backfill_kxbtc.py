"""KXBTC + KXBTC15M historical backfill to DuckDB.

Pulls Kalshi trades for **every settled** market in the configured BTC
series and persists them to a DuckDB table. Resumable: tracks per-ticker
progress in a checkpoint table so reruns skip already-fetched ranges.

Series support (Sprint 4 Day 8 pivot):
  - **KXBTC** (1-hour T-prefix): strike encoded in ticker tail.
  - **KXBTC15M** (15-min directional): strike read from market record's
    `floor_strike`; close_time from `close_time`. Both are persisted to
    the `markets` table during enumeration.

Sprint 4 Day 1-2 redesign: Sprint 1's original script enumerated
`status="open"` markets only — currently-active, future-dated markets
with no trade history. This script uses `HistoricalMarketsRouter` to
enumerate ALL settled markets (recent + archived), then queries
`/historical/trades` per ticker. The `[start, end]` date range filters
markets by their `close_time`.

Usage:
    uv run python scripts/backfill_kxbtc.py --months 6
    uv run python scripts/backfill_kxbtc.py --start 2025-11-01 --end 2026-05-01
    uv run python scripts/backfill_kxbtc.py --db data/kxbtc15m.duckdb --series KXBTC15M

DuckDB schema:
    trades(
        ticker TEXT,
        ts_ms BIGINT,
        price_cents INTEGER,
        count INTEGER,
        taker_side TEXT,
        PRIMARY KEY (ticker, ts_ms, price_cents, taker_side, count)
    )
    markets(
        ticker TEXT PRIMARY KEY,
        series TEXT NOT NULL,           -- "KXBTC" or "KXBTC15M"
        strike_usd DOUBLE NOT NULL,     -- threshold (T-prefix) or floor_strike (15M)
        close_time_ms BIGINT NOT NULL   -- epoch ms
    )
    backfill_progress(
        ticker TEXT PRIMARY KEY,
        last_fetched_ms BIGINT,
        fetched_at TIMESTAMP
    )

The orchestration logic (market enumeration, date chunking, checkpoint
reads/writes, markets-table upsert) is tested in tests/test_backfill_kxbtc.py
against in-memory DuckDB + httpx.MockTransport. Live Kalshi API access is
operator-driven.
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
from phantom.kalshi.discovery import MarketCandidate
from phantom.kalshi.historical import HistoricalMarketsRouter, HistoricalRouter, Trade
from phantom.kalshi.rest import KalshiREST
from phantom.logging import configure_logging, get_logger
from phantom.strategy.tickers import KalshiBtcMarket, from_market_record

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
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY,
    series TEXT NOT NULL,
    strike_usd DOUBLE NOT NULL,
    close_time_ms BIGINT NOT NULL,
    cap_strike_usd DOUBLE
);
-- Backward compat: pre-Sprint-5-Day-7 DBs lack the cap_strike_usd column.
-- DuckDB tolerates ADD COLUMN IF NOT EXISTS on existing tables.
ALTER TABLE markets ADD COLUMN IF NOT EXISTS cap_strike_usd DOUBLE;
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


def upsert_market(
    conn: duckdb.DuckDBPyConnection, market: KalshiBtcMarket,
) -> None:
    """Insert or update the markets row for one ticker.

    The loader prefers this table over ticker-string parsing because
    KXBTC15M strike + close_time cannot be derived from the ticker alone.
    Sprint 5 Day 7: `cap_strike_usd` is set for B-prefix range bins;
    None for single-threshold T-prefix and KXBTC15M markets.
    """
    conn.execute(
        """
        INSERT INTO markets (ticker, series, strike_usd, close_time_ms, cap_strike_usd)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (ticker) DO UPDATE SET
            series = EXCLUDED.series,
            strike_usd = EXCLUDED.strike_usd,
            close_time_ms = EXCLUDED.close_time_ms,
            cap_strike_usd = EXCLUDED.cap_strike_usd
        """,
        [
            market.ticker, market.series, market.strike_usd,
            market.close_time_ms, market.cap_strike_usd,
        ],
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


def _parse_close_time_ms(value: str) -> int | None:
    """Parse a Kalshi `close_time` ISO-8601 string into epoch ms.

    Returns None for unparseable / empty strings (those markets get filtered
    out of date-range matching).
    """
    if not value:
        return None
    s = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


def _within_range(
    cand: MarketCandidate, start_ms: int, end_ms: int,
) -> bool:
    """True iff the candidate's close_time falls within [start_ms, end_ms]."""
    cm = _parse_close_time_ms(cand.close_time)
    if cm is None:
        return False
    return start_ms <= cm <= end_ms


def _candidate_to_record(cand: MarketCandidate) -> dict[str, object]:
    """Build a minimal dict shape consumable by `from_market_record`.

    Bridges discovery's projected `MarketCandidate` back to the original
    dict shape so the unified ticker/strike resolution in
    `from_market_record` can be applied without re-fetching the full
    market record. Sprint 5 Day 7 added `cap_strike` and `strike_type`
    pass-through for B-prefix range bin support.
    """
    return {
        "ticker": cand.ticker,
        "close_time": cand.close_time,
        "floor_strike": cand.floor_strike,
        "cap_strike": cand.cap_strike,
        "strike_type": cand.strike_type,
    }


async def backfill_series(
    rest: KalshiREST,
    db_path: Path,
    *,
    series_ticker: str,
    months: int,
    start_iso: str | None = None,
    end_iso: str | None = None,
) -> int:
    """Backfill every SETTLED market in `series_ticker` whose close_time
    falls within the date range.

    Sprint 4 Day 1-2: enumerates via `HistoricalMarketsRouter.list_all_settled`
    so we get both recent settled (within Kalshi's rolling cutoff) and
    archived markets. Date-range filter applies to each market's `close_time`.
    """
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
    markets_router = HistoricalMarketsRouter(rest)
    trades_router = HistoricalRouter(rest)
    # Push the date filter to Kalshi's /markets?status=settled endpoint
    # (which accepts min_settled_ts/max_settled_ts in epoch seconds).
    # Without this, the recent-source paginates ~300K markets in newest-
    # first order before reaching the requested range — 15-30 min wait.
    all_candidates = await markets_router.list_all_settled(
        series_ticker, page_limit=200,
        min_settled_ts=start_ms // 1000,
        max_settled_ts=end_ms // 1000,
    )
    in_range = [c for c in all_candidates if _within_range(c, start_ms, end_ms)]
    # Filter to BTC markets we can strategy-trade. As of Sprint 5 Day 7,
    # `from_market_record` accepts three shapes:
    #   - KXBTC T-prefix:  strike encoded in ticker (single threshold)
    #   - KXBTC15M:        strike from `floor_strike` (single threshold,
    #                      15-min cadence)
    #   - KXBTC B-prefix:  floor + cap from the market record (range bin,
    #                      `strike_type == "between"`, Sprint 5 Day 7+)
    # Other series (KXSPX, KXETH, etc.) and any record that fails its
    # shape's prerequisites return None and are skipped.
    parsed_markets: list[tuple[MarketCandidate, KalshiBtcMarket]] = []
    for cand in in_range:
        m = from_market_record(_candidate_to_record(cand))
        if m is not None:
            parsed_markets.append((cand, m))
    log.info(
        "backfill_start",
        series=series_ticker,
        all_settled=len(all_candidates),
        in_range=len(in_range),
        btc_markets=len(parsed_markets),
        start_ms=start_ms, end_ms=end_ms,
    )

    total_inserted = 0
    for cand, market in parsed_markets:
        # Persist market metadata BEFORE fetching trades so a partial run
        # still leaves the markets table consistent with whatever trades
        # the loader can pair it with.
        upsert_market(conn, market)
        n = await backfill_one_ticker(
            trades_router, conn, cand.ticker, start_ms, end_ms,
        )
        total_inserted += n
    conn.close()
    log.info("backfill_done", inserted=total_inserted, markets=len(parsed_markets))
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
