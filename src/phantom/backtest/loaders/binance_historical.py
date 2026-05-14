"""Binance historical kline puller for the hybrid backtest dataset.

Sprint 3 ditched the original `backfill_kxbtc.py` historical-data path
(it only enumerates currently-active markets and structurally cannot
produce historical Kalshi data). Instead, we pull real BTC prices from
Binance's public REST API and pair them with a synthesized Kalshi book
(Sprint 2's tanh-clipped mid model).

Endpoint: `GET /api/v3/klines` — public, no auth, ~1200 weight/min rate
limit, max 1000 bars per request. Coinbase fallback is Sprint 4 work.

**Default base URL is `api.binance.us`**, not `api.binance.com`. The
US-Binance subdomain is the US-legal version with the same kline
endpoint shape; `binance.com` returns HTTP 451 (geo-blocked) for US
IPs. Override via `BinanceHistoricalClient(http, base_url=...)` for
non-US deployments.

Cache: local DuckDB at `data/binance.duckdb` (separate from the empty
`data/backfill.duckdb`). Schema is resume-friendly via `klines_progress`.

Tests inject `httpx.MockTransport` to avoid real network calls.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import duckdb
import httpx

from phantom.logging import get_logger

log = get_logger(__name__)


# US-legal Binance subdomain. binance.com returns HTTP 451 for US IPs.
BINANCE_API_BASE = "https://api.binance.us"
BINANCE_COM_API_BASE = "https://api.binance.com"  # Non-US fallback.
DEFAULT_INTERVAL = "1m"
MAX_KLINES_PER_REQUEST = 1000
# Binance's documented rate limit is 1200 weight/min; klines costs 2 weight
# per call → 600 calls/min safe. We default to a small inter-request delay
# rather than a token bucket; production should switch to a proper limiter.
DEFAULT_REQUEST_DELAY_SECONDS = 0.1


INIT_SQL = """
CREATE TABLE IF NOT EXISTS klines (
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    open_ms BIGINT NOT NULL,
    open_price DOUBLE NOT NULL,
    high_price DOUBLE NOT NULL,
    low_price DOUBLE NOT NULL,
    close_price DOUBLE NOT NULL,
    volume DOUBLE NOT NULL,
    PRIMARY KEY (symbol, interval, open_ms)
);
CREATE TABLE IF NOT EXISTS klines_progress (
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    last_fetched_ms BIGINT NOT NULL,
    fetched_at TIMESTAMP,
    PRIMARY KEY (symbol, interval)
);
"""


# -------------------- types --------------------

@dataclass(frozen=True, slots=True)
class KlineRecord:
    """One Binance OHLCV bar. Prices are USD (not cents) — matches
    Sprint 2's `ExternalSnapshot.price: float` convention."""
    symbol: str
    interval: str
    open_ms: int
    open_price: float
    high_price: float
    low_price: float
    close_price: float
    volume: float


# -------------------- parsing --------------------

def _parse_kline(raw: list, symbol: str, interval: str) -> KlineRecord | None:
    """Parse one raw kline array: [openTime, open, high, low, close, volume, ...].

    Binance returns floats as strings (e.g., "91234.56000000"); we coerce.
    Returns None for malformed entries rather than raising.
    """
    if not isinstance(raw, list) or len(raw) < 6:
        return None
    try:
        return KlineRecord(
            symbol=symbol,
            interval=interval,
            open_ms=int(raw[0]),
            open_price=float(raw[1]),
            high_price=float(raw[2]),
            low_price=float(raw[3]),
            close_price=float(raw[4]),
            volume=float(raw[5]),
        )
    except (TypeError, ValueError):
        return None


# -------------------- HTTP client --------------------

class BinanceHistoricalClient:
    """Wraps Binance's public `/api/v3/klines` endpoint.

    No auth. Constructor takes an injectable `httpx.AsyncClient` so tests
    can pass a `MockTransport`. For production use, instantiate a real
    client and pass it in.
    """

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        *,
        base_url: str = BINANCE_API_BASE,
    ) -> None:
        self._http = http_client
        self._base = base_url.rstrip("/")

    async def fetch_page(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        *,
        interval: str = DEFAULT_INTERVAL,
        limit: int = MAX_KLINES_PER_REQUEST,
    ) -> list[KlineRecord]:
        """One paginated call. Up to `limit` bars in [start_ms, end_ms].

        Binance returns bars where `openTime` is in the range; partial-bar
        edge cases at end_ms are inclusive. Raises on HTTP errors so the
        caller can decide to retry.
        """
        if start_ms > end_ms:
            raise ValueError(f"start_ms ({start_ms}) > end_ms ({end_ms})")
        if not 1 <= limit <= MAX_KLINES_PER_REQUEST:
            raise ValueError(
                f"limit must be in [1, {MAX_KLINES_PER_REQUEST}], got {limit}"
            )
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": start_ms,
            "endTime": end_ms,
            "limit": limit,
        }
        resp = await self._http.get(f"{self._base}/api/v3/klines", params=params)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return []
        out: list[KlineRecord] = []
        for raw in data:
            r = _parse_kline(raw, symbol, interval)
            if r is not None:
                out.append(r)
        return out

    async def fetch_range(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        *,
        interval: str = DEFAULT_INTERVAL,
        page_limit: int = MAX_KLINES_PER_REQUEST,
        request_delay_seconds: float = DEFAULT_REQUEST_DELAY_SECONDS,
    ) -> list[KlineRecord]:
        """Paginate through [start_ms, end_ms] until exhausted.

        Advances `start_ms` to the most recent `open_ms + 1` after each
        page, stopping when a page returns fewer than `page_limit` bars
        OR the next start crosses `end_ms`.
        """
        out: list[KlineRecord] = []
        cursor = start_ms
        while cursor <= end_ms:
            page = await self.fetch_page(
                symbol, cursor, end_ms,
                interval=interval, limit=page_limit,
            )
            if not page:
                break
            out.extend(page)
            last_open = page[-1].open_ms
            if last_open <= cursor:
                # Defensive: Binance returned a stale page; stop to avoid loop.
                break
            cursor = last_open + 1
            if len(page) < page_limit:
                break
            if request_delay_seconds > 0:
                await asyncio.sleep(request_delay_seconds)
        return out


# -------------------- DuckDB cache --------------------

def open_binance_db(path: str | Path) -> duckdb.DuckDBPyConnection:
    """Open (or create) the local Binance cache and ensure schema exists."""
    conn = duckdb.connect(str(path))
    conn.execute(INIT_SQL)
    return conn


def insert_klines(
    conn: duckdb.DuckDBPyConnection,
    records: Sequence[KlineRecord],
) -> int:
    """Insert klines with ON CONFLICT DO NOTHING. Returns rows actually inserted."""
    if not records:
        return 0
    rows = [
        (r.symbol, r.interval, r.open_ms,
         r.open_price, r.high_price, r.low_price, r.close_price, r.volume)
        for r in records
    ]
    before = conn.execute("SELECT count(*) FROM klines").fetchone()[0]
    conn.executemany(
        """
        INSERT INTO klines
            (symbol, interval, open_ms,
             open_price, high_price, low_price, close_price, volume)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        rows,
    )
    after = conn.execute("SELECT count(*) FROM klines").fetchone()[0]
    return int(after - before)


def get_last_fetched_ms(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    interval: str,
) -> int | None:
    row = conn.execute(
        "SELECT last_fetched_ms FROM klines_progress "
        "WHERE symbol = ? AND interval = ?",
        [symbol, interval],
    ).fetchone()
    return int(row[0]) if row else None


def upsert_progress(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    interval: str,
    last_fetched_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO klines_progress (symbol, interval, last_fetched_ms, fetched_at)
        VALUES (?, ?, ?, NOW())
        ON CONFLICT (symbol, interval) DO UPDATE SET
            last_fetched_ms = EXCLUDED.last_fetched_ms,
            fetched_at = NOW()
        """,
        [symbol, interval, last_fetched_ms],
    )


def read_klines(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    start_ms: int,
    end_ms: int,
    *,
    interval: str = DEFAULT_INTERVAL,
) -> list[KlineRecord]:
    """Read cached klines in [start_ms, end_ms] for a symbol/interval, sorted by time."""
    rows = conn.execute(
        """
        SELECT symbol, interval, open_ms,
               open_price, high_price, low_price, close_price, volume
        FROM klines
        WHERE symbol = ? AND interval = ?
          AND open_ms >= ? AND open_ms <= ?
        ORDER BY open_ms
        """,
        [symbol, interval, start_ms, end_ms],
    ).fetchall()
    return [
        KlineRecord(
            symbol=r[0], interval=r[1], open_ms=int(r[2]),
            open_price=float(r[3]), high_price=float(r[4]),
            low_price=float(r[5]), close_price=float(r[6]),
            volume=float(r[7]),
        )
        for r in rows
    ]


# -------------------- end-to-end fetch + cache --------------------

async def fetch_range_to_cache(
    client: BinanceHistoricalClient,
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    start_ms: int,
    end_ms: int,
    *,
    interval: str = DEFAULT_INTERVAL,
    chunk_ms: int | None = None,
    resume: bool = True,
) -> int:
    """Fetch klines for `symbol` over [start_ms, end_ms], write to cache.

    `chunk_ms` controls how much range is requested per Binance call;
    None lets `fetch_range` use its internal pagination (1000 bars).
    `resume=True` advances the start to `last_fetched_ms + 1` if a prior
    run already cached part of this range.

    Returns total rows newly inserted (duplicates dropped).
    """
    if resume:
        last = get_last_fetched_ms(conn, symbol, interval)
        if last is not None and last >= start_ms:
            start_ms = last + 1
    if start_ms > end_ms:
        log.info(
            "binance_fetch_skip",
            symbol=symbol, interval=interval, reason="already up to date",
        )
        return 0

    total_inserted = 0
    cursor = start_ms
    # If chunk_ms is None, fetch_range internally paginates. Otherwise we
    # chunk at the caller's chosen size so progress can be checkpointed.
    while cursor <= end_ms:
        slice_end = end_ms if chunk_ms is None else min(cursor + chunk_ms - 1, end_ms)
        records = await client.fetch_range(
            symbol, cursor, slice_end, interval=interval,
        )
        if not records:
            break
        inserted = insert_klines(conn, records)
        total_inserted += inserted
        last_ms = records[-1].open_ms
        upsert_progress(conn, symbol, interval, last_ms)
        log.info(
            "binance_fetch_chunk",
            symbol=symbol, interval=interval,
            chunk_start=cursor, chunk_end=slice_end,
            fetched=len(records), inserted=inserted,
        )
        if chunk_ms is None:
            # fetch_range already exhausted the whole range.
            break
        cursor = last_ms + 1

    return total_inserted


# -------------------- iteration helper for downstream consumers --------------------

def iter_klines(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    *,
    interval: str = DEFAULT_INTERVAL,
    batch_size: int = 10_000,
) -> Iterable[KlineRecord]:
    """Stream all cached klines for symbol/interval in ascending time order.

    Batched to avoid loading 6 months of 1-minute bars (260K rows) into
    memory at once. Day 3's hybrid generator consumes via this.
    """
    offset = 0
    while True:
        rows = conn.execute(
            """
            SELECT symbol, interval, open_ms,
                   open_price, high_price, low_price, close_price, volume
            FROM klines
            WHERE symbol = ? AND interval = ?
            ORDER BY open_ms
            LIMIT ? OFFSET ?
            """,
            [symbol, interval, batch_size, offset],
        ).fetchall()
        if not rows:
            return
        for r in rows:
            yield KlineRecord(
                symbol=r[0], interval=r[1], open_ms=int(r[2]),
                open_price=float(r[3]), high_price=float(r[4]),
                low_price=float(r[5]), close_price=float(r[6]),
                volume=float(r[7]),
            )
        if len(rows) < batch_size:
            return
        offset += batch_size
