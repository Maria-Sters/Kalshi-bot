"""Sprint 5 Step B — Coinbase historical candle loader tests.

Mirror of test_loaders_binance.py for the new Coinbase client. httpx.
MockTransport for fake REST; in-memory DuckDB for the cache. No real
network calls, no temp files.

Coinbase's API differs from Binance in three important ways the tests
verify:
  1. Candle field order: [time, low, high, open, close, volume]
     (Binance: [openTime, open, high, low, close, volume, ...])
  2. Time unit: SECONDS (Binance: ms)
  3. Response order: NEWEST-FIRST (Binance: oldest-first)

Our loader normalizes all of these so downstream KlineRecord consumers
don't know which exchange they're reading from.
"""
from __future__ import annotations

from collections.abc import Callable
from itertools import pairwise

import httpx
import pytest

from phantom.backtest.loaders.binance_historical import KlineRecord
from phantom.backtest.loaders.coinbase_historical import (
    CoinbaseHistoricalClient,
    _parse_candle,
    fetch_range_to_cache,
    get_last_fetched_ms,
    insert_klines,
    iter_klines,
    open_coinbase_db,
    read_klines,
    upsert_progress,
)


def _candle(
    time_s: int, price: float = 90_000.0, vol: float = 1.0,
) -> list:
    """Build a Coinbase candle array: [time_s, low, high, open, close, volume]."""
    return [time_s, price, price, price, price, vol]


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> CoinbaseHistoricalClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(
        transport=transport, base_url="https://api.exchange.coinbase.com",
    )
    return CoinbaseHistoricalClient(http)


# -------------------- _parse_candle --------------------

def test_parse_candle_happy_path() -> None:
    raw = _candle(1_700_000_000, price=91_234.56, vol=2.5)
    rec = _parse_candle(raw, "BTC-USD", "1m")
    assert rec is not None
    assert rec.symbol == "BTC-USD"
    assert rec.interval == "1m"
    # Normalized to ms.
    assert rec.open_ms == 1_700_000_000_000
    assert rec.open_price == pytest.approx(91_234.56)
    assert rec.high_price == pytest.approx(91_234.56)
    assert rec.low_price == pytest.approx(91_234.56)
    assert rec.close_price == pytest.approx(91_234.56)
    assert rec.volume == pytest.approx(2.5)


def test_parse_candle_field_order_low_high_open_close() -> None:
    """The order is [time, low, high, open, close, volume] — verify each."""
    raw = [1_700_000_000, 100.0, 110.0, 105.0, 108.0, 3.0]
    rec = _parse_candle(raw, "BTC-USD", "1m")
    assert rec is not None
    assert rec.low_price == 100.0
    assert rec.high_price == 110.0
    assert rec.open_price == 105.0
    assert rec.close_price == 108.0
    assert rec.volume == 3.0


def test_parse_candle_rejects_short_array() -> None:
    assert _parse_candle([1, 2, 3], "BTC-USD", "1m") is None


def test_parse_candle_rejects_non_list() -> None:
    assert _parse_candle("not-a-list", "BTC-USD", "1m") is None
    assert _parse_candle({"foo": "bar"}, "BTC-USD", "1m") is None


def test_parse_candle_rejects_non_numeric() -> None:
    raw = [1, "low", 2.0, 3.0, 4.0, 5.0]
    assert _parse_candle(raw, "BTC-USD", "1m") is None


# -------------------- fetch_page --------------------

@pytest.mark.asyncio
async def test_fetch_page_returns_parsed_candles_sorted_ascending() -> None:
    """Coinbase returns newest-first; loader must sort ascending."""
    bars = [_candle(1_700_000_000 + i * 60, price=90_000 + i) for i in range(3)]
    bars_reversed = list(reversed(bars))  # mimics Coinbase's newest-first ordering

    def handler(request: httpx.Request) -> httpx.Response:
        assert "/products/BTC-USD/candles" in request.url.path
        assert request.url.params["granularity"] == "60"
        return httpx.Response(200, json=bars_reversed)

    client = make_client(handler)
    page = await client.fetch_page(
        "BTC-USD", 1_700_000_000_000, 1_700_000_180_000,
    )
    assert len(page) == 3
    # Ascending: oldest first.
    assert page[0].open_ms == 1_700_000_000_000
    assert page[2].open_ms == 1_700_000_120_000


@pytest.mark.asyncio
async def test_fetch_page_handles_empty_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = make_client(handler)
    page = await client.fetch_page(
        "BTC-USD", 1_700_000_000_000, 1_700_000_180_000,
    )
    assert page == []


@pytest.mark.asyncio
async def test_fetch_page_skips_malformed_entries() -> None:
    bars = [
        _candle(1_700_000_000, price=90_000),
        "not-a-list",  # malformed
        _candle(1_700_000_060, price=90_100),
        [1, 2],  # too short
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bars)

    client = make_client(handler)
    page = await client.fetch_page(
        "BTC-USD", 1_700_000_000_000, 1_700_000_180_000,
    )
    assert len(page) == 2  # only the two well-formed entries
    assert page[0].open_price == pytest.approx(90_000)
    assert page[1].open_price == pytest.approx(90_100)


@pytest.mark.asyncio
async def test_fetch_page_rejects_inverted_range() -> None:
    client = make_client(lambda _: httpx.Response(200, json=[]))
    with pytest.raises(ValueError, match="start_ms"):
        await client.fetch_page("BTC-USD", 100, 50)


@pytest.mark.asyncio
async def test_fetch_page_rejects_unsupported_interval() -> None:
    client = make_client(lambda _: httpx.Response(200, json=[]))
    with pytest.raises(ValueError, match="unsupported interval"):
        await client.fetch_page("BTC-USD", 100, 200, interval="2m")


@pytest.mark.asyncio
async def test_fetch_page_raises_on_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limit"})

    client = make_client(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await client.fetch_page(
            "BTC-USD", 1_700_000_000_000, 1_700_000_180_000,
        )


# -------------------- fetch_range --------------------

@pytest.mark.asyncio
async def test_fetch_range_paginates_across_300_candle_chunks() -> None:
    """Requesting >300 candles requires multiple chunks."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        start_s = int(request.url.params["start"])
        end_s = int(request.url.params["end"])
        # Return one candle per minute in [start, end], up to 300.
        candles = []
        t = start_s
        while t <= end_s and len(candles) < 300:
            candles.append(_candle(t, price=90_000 + (t // 60) % 100))
            t += 60
        # Coinbase newest-first.
        return httpx.Response(200, json=list(reversed(candles)))

    client = make_client(handler)
    # Request 600 candles (10 hours of 1-min) → 2 pages of ~300 each.
    start_ms = 1_700_000_000_000
    end_ms = start_ms + 600 * 60_000
    result = await client.fetch_range(
        "BTC-USD", start_ms, end_ms, request_delay_seconds=0,
    )
    assert call_count["n"] >= 2
    assert len(result) > 300  # exceeded the per-page cap
    # Ascending order across pages.
    for a, b in pairwise(result):
        assert a.open_ms < b.open_ms


@pytest.mark.asyncio
async def test_fetch_range_stops_on_empty_page() -> None:
    """Single-chunk range that returns empty → empty result (not infinite loop).

    On an all-empty range smaller than the chunk window, the loop advances
    cursor past end_ms on the first empty chunk and exits cleanly.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = make_client(handler)
    result = await client.fetch_range(
        "BTC-USD", 1_700_000_000_000, 1_700_000_180_000,
        request_delay_seconds=0,
    )
    assert result == []


@pytest.mark.asyncio
async def test_fetch_range_skips_empty_gap_then_finds_data() -> None:
    """Coinbase has genuine mid-range gaps (e.g. 2026-05-08 01:17-07:47).

    A v1 of fetch_range terminated on the first empty page, silently
    truncating the cache at every gap. The fix: skip empty chunks and
    continue until cursor passes end_ms or the empty-streak guard fires.

    Property under test: after seeing an empty page, fetch_range issues
    at least one more request (does not break on first empty).
    """
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        # Call #2 returns empty (the "gap"); all other calls return 1 candle.
        if call_count["n"] == 2:
            return httpx.Response(200, json=[])
        start_s = int(request.url.params["start"])
        # Return a candle 1 min into the chunk so cursor advances past start.
        return httpx.Response(200, json=[_candle(start_s + 60, price=90_000)])

    client = make_client(handler)
    chunk_window_ms = 299 * 60_000  # ~5h
    start_ms = 1_700_000_000_000
    end_ms = start_ms + 4 * chunk_window_ms  # enough for >2 chunks

    result = await client.fetch_range(
        "BTC-USD", start_ms, end_ms, request_delay_seconds=0,
    )
    # v1 (buggy): call_count == 2, result empty after the gap.
    # Fix: at least one more request was issued after the empty page.
    assert call_count["n"] >= 3
    assert len(result) >= 2


@pytest.mark.asyncio
async def test_fetch_range_bails_after_max_consecutive_empties() -> None:
    """Bail out instead of spinning forever on a sustained outage."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json=[])

    client = make_client(handler)
    # Range big enough that >10 chunks fit — would loop 50+ times without
    # the MAX_CONSECUTIVE_EMPTY_CHUNKS guard.
    chunk_window_ms = 299 * 60_000
    start_ms = 1_700_000_000_000
    end_ms = start_ms + 50 * chunk_window_ms

    result = await client.fetch_range(
        "BTC-USD", start_ms, end_ms, request_delay_seconds=0,
    )
    # Stops at MAX_CONSECUTIVE_EMPTY_CHUNKS (10) — plus the chunk that
    # triggered the bail, so up to ~10 calls, not 50.
    assert result == []
    assert call_count["n"] <= 12  # 10 + a safety margin


# -------------------- DuckDB cache --------------------

def test_open_coinbase_db_creates_both_tables() -> None:
    conn = open_coinbase_db(":memory:")
    try:
        names = {
            r[0] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='main'",
            ).fetchall()
        }
        assert "klines" in names
        assert "klines_progress" in names
    finally:
        conn.close()


def test_insert_klines_returns_inserted_count() -> None:
    conn = open_coinbase_db(":memory:")
    try:
        records = [
            KlineRecord(
                symbol="BTC-USD", interval="1m",
                open_ms=1_700_000_000_000 + i * 60_000,
                open_price=90_000.0 + i, high_price=90_001.0 + i,
                low_price=89_999.0 + i, close_price=90_000.5 + i,
                volume=1.0,
            )
            for i in range(5)
        ]
        n = insert_klines(conn, records)
        assert n == 5
    finally:
        conn.close()


def test_insert_klines_dedupes_on_primary_key() -> None:
    conn = open_coinbase_db(":memory:")
    try:
        r = KlineRecord(
            symbol="BTC-USD", interval="1m",
            open_ms=1_700_000_000_000,
            open_price=90_000.0, high_price=90_001.0,
            low_price=89_999.0, close_price=90_000.5, volume=1.0,
        )
        insert_klines(conn, [r])
        # Re-insert same record.
        n_second = insert_klines(conn, [r])
        assert n_second == 0
    finally:
        conn.close()


def test_progress_upsert_then_read() -> None:
    conn = open_coinbase_db(":memory:")
    try:
        assert get_last_fetched_ms(conn, "BTC-USD", "1m") is None
        upsert_progress(conn, "BTC-USD", "1m", 12345)
        assert get_last_fetched_ms(conn, "BTC-USD", "1m") == 12345
        upsert_progress(conn, "BTC-USD", "1m", 99999)
        assert get_last_fetched_ms(conn, "BTC-USD", "1m") == 99999
    finally:
        conn.close()


def test_read_klines_returns_records_in_time_order() -> None:
    conn = open_coinbase_db(":memory:")
    try:
        # Insert out of order.
        ts = [1_700_000_120_000, 1_700_000_000_000, 1_700_000_060_000]
        records = [
            KlineRecord(
                symbol="BTC-USD", interval="1m",
                open_ms=t, open_price=90_000.0, high_price=90_000.0,
                low_price=90_000.0, close_price=90_000.0, volume=1.0,
            )
            for t in ts
        ]
        insert_klines(conn, records)
        out = read_klines(
            conn, "BTC-USD", 1_700_000_000_000, 1_700_000_120_000,
        )
        assert [r.open_ms for r in out] == sorted(ts)
    finally:
        conn.close()


def test_iter_klines_yields_all_in_time_order() -> None:
    conn = open_coinbase_db(":memory:")
    try:
        for i in range(7):
            insert_klines(conn, [
                KlineRecord(
                    symbol="BTC-USD", interval="1m",
                    open_ms=1_700_000_000_000 + i * 60_000,
                    open_price=90_000.0, high_price=90_000.0,
                    low_price=90_000.0, close_price=90_000.0, volume=1.0,
                ),
            ])
        got = list(iter_klines(conn, "BTC-USD", batch_size=3))
        assert len(got) == 7
        opens = [r.open_ms for r in got]
        assert opens == sorted(opens)
    finally:
        conn.close()


# -------------------- end-to-end --------------------

@pytest.mark.asyncio
async def test_fetch_range_to_cache_writes_and_resumes() -> None:
    """Two consecutive calls: second one resumes past the first's progress."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        start_s = int(request.url.params["start"])
        end_s = int(request.url.params["end"])
        candles = []
        t = start_s
        while t <= end_s and len(candles) < 300:
            candles.append(_candle(t))
            t += 60
        return httpx.Response(200, json=list(reversed(candles)))

    client = make_client(handler)
    conn = open_coinbase_db(":memory:")
    try:
        start_ms = 1_700_000_000_000
        end_ms = start_ms + 5 * 60_000
        inserted_1 = await fetch_range_to_cache(
            client, conn, "BTC-USD", start_ms, end_ms,
        )
        assert inserted_1 > 0

        # Second call with resume=True should skip the cached range.
        call_count_before = call_count["n"]
        inserted_2 = await fetch_range_to_cache(
            client, conn, "BTC-USD", start_ms, end_ms, resume=True,
        )
        # No new data inserted (range already cached).
        assert inserted_2 == 0
        # Still issues maybe 1 call to discover empty range, or zero if
        # the resume short-circuits before any HTTP. The behavior is:
        # if last_fetched >= end_ms, function returns 0 without any call.
        assert call_count["n"] <= call_count_before + 1
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_fetch_range_to_cache_no_resume_refetches() -> None:
    """resume=False refetches even if cached."""
    def handler(request: httpx.Request) -> httpx.Response:
        start_s = int(request.url.params["start"])
        return httpx.Response(200, json=[_candle(start_s)])

    client = make_client(handler)
    conn = open_coinbase_db(":memory:")
    try:
        await fetch_range_to_cache(
            client, conn, "BTC-USD",
            1_700_000_000_000, 1_700_000_060_000,
        )
        # Same range, resume=False: should attempt the call again.
        inserted = await fetch_range_to_cache(
            client, conn, "BTC-USD",
            1_700_000_000_000, 1_700_000_060_000,
            resume=False,
        )
        # Re-insert of same row hits ON CONFLICT, so 0 new rows.
        assert inserted == 0
    finally:
        conn.close()
