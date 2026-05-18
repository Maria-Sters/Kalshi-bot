"""Pull historical BTC-USD candles from Coinbase Exchange into a DuckDB cache.

Sprint 5 Step B. Paired with the existing Binance backfill
(`scripts/backfill_binance.py`), Coinbase data lets the project construct
a BRTI-proxy external signal that's closer to what Kalshi actually
settles on (CF Benchmarks BRTI includes Coinbase as a constituent;
Binance is NOT a constituent).

Usage:
    uv run python scripts/backfill_coinbase.py
    uv run python scripts/backfill_coinbase.py --months 1 --product BTC-USD
    uv run python scripts/backfill_coinbase.py --start 2026-05-01 --end 2026-05-15

No auth required - Coinbase Exchange's public REST is open at ~10 req/s.
Resumable via klines_progress: a prior partial run resumes from
last_fetched_ms + 1.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from phantom.backtest.loaders.coinbase_historical import (
    COINBASE_API_BASE,
    CoinbaseHistoricalClient,
    fetch_range_to_cache,
    open_coinbase_db,
)
from phantom.logging import configure_logging, get_logger

log = get_logger(__name__)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--product", default="BTC-USD",
        help="Coinbase product id (default BTC-USD)",
    )
    p.add_argument("--interval", default="1m",
                   help="Candle interval (1m|5m|15m|1h|6h|1d; default 1m)")
    p.add_argument("--months", type=int, default=1,
                   help="Lookback months (default 1; ignored if --start is set)")
    p.add_argument("--start", help="ISO start date (overrides --months)")
    p.add_argument("--end", help="ISO end date (default: now)")
    p.add_argument(
        "--db", default="data/coinbase.duckdb",
        help="Path to DuckDB cache (default data/coinbase.duckdb)",
    )
    p.add_argument(
        "--no-resume", action="store_true",
        help="Ignore klines_progress; refetch the full range",
    )
    p.add_argument(
        "--base-url", default=COINBASE_API_BASE,
        help=f"Coinbase API base (default {COINBASE_API_BASE})",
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

    conn = open_coinbase_db(db_path)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
    ) as http:
        client = CoinbaseHistoricalClient(http, base_url=args.base_url)
        log.info(
            "coinbase_backfill_start",
            product=args.product, interval=args.interval,
            start_ms=start_ms, end_ms=end_ms,
            resume=not args.no_resume,
        )
        inserted = await fetch_range_to_cache(
            client, conn,
            args.product, start_ms, end_ms,
            interval=args.interval,
            resume=not args.no_resume,
        )

    total = conn.execute(
        "SELECT count(*) FROM klines WHERE symbol = ? AND interval = ?",
        [args.product, args.interval],
    ).fetchone()[0]
    conn.close()
    log.info(
        "coinbase_backfill_done",
        product=args.product, interval=args.interval,
        inserted=inserted, total_cached=total,
    )
    print(
        f"Inserted {inserted} candles ({args.product} {args.interval}); "
        f"total cached: {total}"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
