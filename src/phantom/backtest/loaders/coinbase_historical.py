"""Coinbase Exchange historical candle puller for the BRTI-proxy backtest.

Sprint 5 Step B (`Sprint 4 retro open item #4 alternative pathway`).
Sprint 5's findings established that Binance-only external signals are
insufficient: Kalshi settles on CF Benchmarks BRTI, which is a multi-
exchange volume-weighted index of BTC. Binance is NOT a BRTI constituent.

This module pulls BTC-USD 1-minute candles from Coinbase Exchange's public
REST API. Coinbase IS a BRTI constituent — pairing Binance and Coinbase
gives a Sprint-2-Consensus-grade external signal that's much closer to
what Kalshi actually settles on. Future Sprint 5 work: add Kraken + a
real-VWAP aggregator for fuller BRTI replication.

Endpoint: `GET /products/{product_id}/candles?granularity=60&start=...&end=...`
  - Public, no auth, ~10 req/s rate limit
  - Max 300 candles per request
  - Response shape: array of `[time_s, low, high, open, close, volume]`
    (NOTE: different field order AND time unit than Binance — Coinbase
    uses unix SECONDS, Binance uses milliseconds)
  - Response order: newest-first (we reverse to ascending)

Cache: local DuckDB at `data/coinbase.duckdb` (separate from
`data/binance.duckdb`). Schema mirrors `binance_historical` so the
hybrid backtest loader can read either source via the same
`KlineRecord` shape.

Tests inject `httpx.MockTransport` to avoid real network calls.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from pathlib import Path

import duckdb
import httpx

from phantom.backtest.loaders.binance_historical import KlineRecord
from phantom.logging import get_logger

log = get_logger(__name__)


COINBASE_API_BASE = "https://api.exchange.coinbase.com"
DEFAULT_INTERVAL = "1m"
# Granularity mapping: Coinbase only accepts specific seconds values.
_INTERVAL_TO_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "1d": 86400,
}
MAX_CANDLES_PER_REQUEST = 300
DEFAULT_REQUEST_DELAY_SECONDS = 0.1
# If this many chunks in a row return zero candles, assume we've passed
# the end of available data and stop the loop. Tuned for the BTC-USD
# 1m series: empirical gaps are short (single chunks), longer outages
# are likely the end of the cached history.
MAX_CONSECUTIVE_EMPTY_CHUNKS = 10


# Schema mirrors binance_historical.INIT_SQL exactly so the two caches
# can be read by the same downstream code.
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


# -------------------- parsing --------------------

def _parse_candle(
    raw: list, symbol: str, interval: str,
) -> KlineRecord | None:
    """Parse one Coinbase candle: [time_seconds, low, high, open, close, volume].

    Note the field order is DIFFERENT from Binance ([openTime, open, high,
    low, close, volume, ...]). Coinbase also uses seconds where Binance
    uses milliseconds. We normalize to milliseconds in `open_ms` so the
    downstream `KlineRecord` consumers don't need to know which exchange
    they're reading from.
    """
    if not isinstance(raw, list) or len(raw) < 6:
        return None
    try:
        time_s = int(raw[0])
        low = float(raw[1])
        high = float(raw[2])
        opn = float(raw[3])
        close = float(raw[4])
        volume = float(raw[5])
    except (TypeError, ValueError):
        return None
    return KlineRecord(
        symbol=symbol,
        interval=interval,
        open_ms=time_s * 1000,  # normalize to ms
        open_price=opn,
        high_price=high,
        low_price=low,
        close_price=close,
        volume=volume,
    )


# -------------------- HTTP client --------------------

class CoinbaseHistoricalClient:
    """Wraps Coinbase Exchange's public `/products/{id}/candles` endpoint.

    No auth. Constructor takes an injectable `httpx.AsyncClient` so tests
    can pass a `MockTransport`. For production use, instantiate a real
    client and pass it in.
    """

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        *,
        base_url: str = COINBASE_API_BASE,
    ) -> None:
        self._http = http_client
        self._base = base_url.rstrip("/")

    async def fetch_page(
        self,
        product_id: str,
        start_ms: int,
        end_ms: int,
        *,
        interval: str = DEFAULT_INTERVAL,
    ) -> list[KlineRecord]:
        """One Coinbase call. Up to 300 candles in [start_ms, end_ms].

        Coinbase auto-enforces a 300-candle cap. If the requested range
        spans more than 300 * granularity_seconds, the response is
        truncated to the most recent 300 within the range (Coinbase
        returns newest-first). The caller's `fetch_range` must chunk
        appropriately to avoid losing older data.
        """
        if start_ms > end_ms:
            raise ValueError(f"start_ms ({start_ms}) > end_ms ({end_ms})")
        granularity_s = _INTERVAL_TO_SECONDS.get(interval)
        if granularity_s is None:
            raise ValueError(
                f"unsupported interval {interval!r}; "
                f"expected one of {list(_INTERVAL_TO_SECONDS)}"
            )
        # Coinbase wants ISO strings or unix seconds; using seconds is simpler.
        params = {
            "granularity": granularity_s,
            "start": start_ms // 1000,
            "end": end_ms // 1000,
        }
        resp = await self._http.get(
            f"{self._base}/products/{product_id}/candles",
            params=params,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return []
        out: list[KlineRecord] = []
        for raw in data:
            r = _parse_candle(raw, product_id, interval)
            if r is not None:
                out.append(r)
        # Coinbase returns newest-first; we want ascending for caller
        # consistency with Binance's order.
        out.sort(key=lambda r: r.open_ms)
        return out

    async def fetch_range(
        self,
        product_id: str,
        start_ms: int,
        end_ms: int,
        *,
        interval: str = DEFAULT_INTERVAL,
        request_delay_seconds: float = DEFAULT_REQUEST_DELAY_SECONDS,
    ) -> list[KlineRecord]:
        """Paginate through [start_ms, end_ms] using Coinbase's 300-candle cap.

        Coinbase doesn't have a cursor; we advance start by chunks of
        `300 * granularity_seconds` to stay under the cap. The internal
        chunking is the same shape as Binance's, just sized for
        Coinbase's smaller per-request limit.

        Empty-page handling: Coinbase's BTC-USD history does contain
        genuine gaps (e.g. 2026-05-08 01:17 - 07:47 has zero candles —
        confirmed via direct probe). A v1 of this loop terminated on
        the first empty page, which silently truncated the cache at the
        first gap. The current loop advances `cursor` by the full chunk
        window on empty and continues; a structured warning is emitted
        per gap. We additionally bail out after
        `MAX_CONSECUTIVE_EMPTY_CHUNKS` consecutive empties to avoid
        spinning on a sustained outage at the end of the range.
        """
        granularity_s = _INTERVAL_TO_SECONDS.get(interval)
        if granularity_s is None:
            raise ValueError(f"unsupported interval {interval!r}")
        # Each chunk covers at most 300 candles. Add a small safety margin.
        chunk_window_ms = (MAX_CANDLES_PER_REQUEST - 1) * granularity_s * 1000

        granularity_ms = granularity_s * 1000
        out: list[KlineRecord] = []
        cursor = start_ms
        consecutive_no_progress = 0
        while cursor <= end_ms:
            slice_end = min(cursor + chunk_window_ms, end_ms)
            page = await self.fetch_page(
                product_id, cursor, slice_end, interval=interval,
            )
            # "No progress" = empty chunk OR a chunk where the newest
            # candle is before our cursor (resume boundary returned
            # the duplicate candle we already cached). Both advance
            # cursor past the chunk window and continue.
            last_open_ms = page[-1].open_ms if page else -1
            if not page or last_open_ms < cursor:
                consecutive_no_progress += 1
                log.warning(
                    "coinbase_empty_chunk",
                    product=product_id, interval=interval,
                    chunk_start_ms=cursor, chunk_end_ms=slice_end,
                    page_size=len(page),
                    consecutive_no_progress=consecutive_no_progress,
                )
                if consecutive_no_progress >= MAX_CONSECUTIVE_EMPTY_CHUNKS:
                    log.warning(
                        "coinbase_giving_up_at_empty_streak",
                        product=product_id,
                        cursor_ms=cursor, end_ms=end_ms,
                        consecutive_no_progress=consecutive_no_progress,
                    )
                    break
                cursor = slice_end + granularity_ms
                if request_delay_seconds > 0:
                    await asyncio.sleep(request_delay_seconds)
                continue
            consecutive_no_progress = 0
            out.extend(page)
            cursor = last_open_ms + granularity_ms
            if request_delay_seconds > 0:
                await asyncio.sleep(request_delay_seconds)
        return out


# -------------------- DuckDB cache --------------------
# Schema is identical to binance_historical's so the same downstream code
# (e.g., kalshi_db loader's `read_klines`) works against either DB.

def open_coinbase_db(path: str | Path) -> duckdb.DuckDBPyConnection:
    """Open (or create) the local Coinbase cache and ensure schema exists."""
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
    """Read cached klines in [start_ms, end_ms] for a product/interval."""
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
    client: CoinbaseHistoricalClient,
    conn: duckdb.DuckDBPyConnection,
    product_id: str,
    start_ms: int,
    end_ms: int,
    *,
    interval: str = DEFAULT_INTERVAL,
    resume: bool = True,
) -> int:
    """Fetch candles for `product_id` over [start_ms, end_ms], write to cache.

    `resume=True` advances start to `last_fetched_ms + 1` if a prior run
    already cached part of this range.

    Returns total rows newly inserted (duplicates dropped).
    """
    if resume:
        last = get_last_fetched_ms(conn, product_id, interval)
        if last is not None and last >= start_ms:
            granularity_s = _INTERVAL_TO_SECONDS.get(interval)
            if granularity_s is None:
                raise ValueError(f"unsupported interval {interval!r}")
            # Advance one full candle past the last cached open_ms.
            # Bumping by just 1ms would let Coinbase round-down on its
            # seconds parameter and return the duplicate boundary candle,
            # which triggers the no-progress guard.
            start_ms = last + (granularity_s * 1000)
    if start_ms > end_ms:
        log.info(
            "coinbase_fetch_skip",
            product=product_id, interval=interval, reason="already up to date",
        )
        return 0

    records = await client.fetch_range(
        product_id, start_ms, end_ms, interval=interval,
    )
    if not records:
        return 0
    inserted = insert_klines(conn, records)
    last_ms = records[-1].open_ms
    upsert_progress(conn, product_id, interval, last_ms)
    log.info(
        "coinbase_fetch_done",
        product=product_id, interval=interval,
        chunk_start=start_ms, chunk_end=end_ms,
        fetched=len(records), inserted=inserted,
    )
    return inserted


def iter_klines(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    *,
    interval: str = DEFAULT_INTERVAL,
    batch_size: int = 10_000,
) -> Iterable[KlineRecord]:
    """Stream all cached candles for product/interval in ascending time order."""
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
