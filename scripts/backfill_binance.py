"""Pull historical BTC klines from Binance into a local DuckDB cache.

Sprint 3 Day 1-2. The hybrid backtest dataset (Day 3) pairs real BTC
prices from this cache with Sprint 2's synthesized Kalshi orderbook.

Usage:
    uv run python scripts/backfill_binance.py
    uv run python scripts/backfill_binance.py --months 6 --symbol BTCUSDT
    uv run python scripts/backfill_binance.py --start 2025-11-01 --end 2026-04-30
    uv run python scripts/backfill_binance.py --db data/binance.duckdb --interval 1m

No auth required — Binance's public REST API is open. Resumable via
`klines_progress` table: if a prior run partially completed, the next
run picks up at `last_fetched_ms + 1`.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from phantom.backtest.loaders import (
    BinanceHistoricalClient,
    fetch_range_to_cache,
    open_binance_db,
)
from phantom.backtest.loaders.binance_historical import BINANCE_API_BASE
from phantom.logging import configure_logging, get_logger

log = get_logger(__name__)


# Chunk size for checkpointing — 1 day of 1-minute bars (1440) fits in a
# single Binance call (1000-bar max). Chunking by day means each checkpoint
# represents at most one day of work, so a Ctrl-C costs at most one day's
# re-fetch on resume.
DEFAULT_CHUNK_DAYS = 1


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--symbol", default="BTCUSDT", help="Binance symbol (default BTCUSDT)")
    p.add_argument("--interval", default="1m", help="Kline interval (default 1m)")
    p.add_argument("--months", type=int, default=6,
                   help="Lookback months (default 6; ignored if --start is set)")
    p.add_argument("--start", help="ISO start date (overrides --months)")
    p.add_argument("--end", help="ISO end date (default: now)")
    p.add_argument(
        "--db", default="data/binance.duckdb",
        help="Path to DuckDB cache (default data/binance.duckdb)",
    )
    p.add_argument(
        "--chunk-days", type=int, default=DEFAULT_CHUNK_DAYS,
        help=f"Days per checkpoint (default {DEFAULT_CHUNK_DAYS})",
    )
    p.add_argument(
        "--no-resume", action="store_true",
        help="Ignore klines_progress; refetch the full range",
    )
    p.add_argument(
        "--base-url", default=BINANCE_API_BASE,
        help=f"Binance API base (default {BINANCE_API_BASE} for US IPs; "
             f"use https://api.binance.com from non-US locations)",
    )
    p.add_argument("--log-level", default="INFO")
    return p.parse_args(argv)


def _resolve_range(args: argparse.Namespace) -> tuple[int, int]:
    if args.end:
        end_dt = datetime.fromisoformat(args.end).replace(tzinfo=UTC)
    else:
        end_dt = datetime.now(UTC)
    if args.start:
        start_dt = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    else:
        start_dt = end_dt - timedelta(days=args.months * 30)
    return (
        int(start_dt.timestamp() * 1000),
        int(end_dt.timestamp() * 1000),
    )


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    configure_logging(level=args.log_level)

    start_ms, end_ms = _resolve_range(args)
    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = open_binance_db(db_path)
    chunk_ms = args.chunk_days * 86_400_000

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
    ) as http:
        client = BinanceHistoricalClient(http, base_url=args.base_url)
        log.info(
            "binance_backfill_start",
            symbol=args.symbol, interval=args.interval,
            start_ms=start_ms, end_ms=end_ms,
            chunk_days=args.chunk_days, resume=not args.no_resume,
        )
        inserted = await fetch_range_to_cache(
            client, conn,
            args.symbol, start_ms, end_ms,
            interval=args.interval,
            chunk_ms=chunk_ms,
            resume=not args.no_resume,
        )

    total = conn.execute(
        "SELECT count(*) FROM klines WHERE symbol = ? AND interval = ?",
        [args.symbol, args.interval],
    ).fetchone()[0]
    conn.close()
    log.info(
        "binance_backfill_done",
        symbol=args.symbol, interval=args.interval,
        inserted=inserted, total_cached=total,
    )
    print(
        f"Inserted {inserted} klines ({args.symbol} {args.interval}); "
        f"total cached: {total}"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
