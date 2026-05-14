"""Sprint 3 Day 1-2 — Binance historical kline loader tests.

Strategy: httpx.MockTransport for fake REST, in-memory DuckDB (`:memory:`)
for the cache. No real network calls, no temp files.
"""
from __future__ import annotations

import json
from collections.abc import Callable

import duckdb
import httpx
import pytest

from phantom.backtest.loaders import (
    BinanceHistoricalClient,
    KlineRecord,
    fetch_range_to_cache,
    get_last_fetched_ms,
    insert_klines,
    iter_klines,
    open_binance_db,
    read_klines,
    upsert_progress,
)
from phantom.backtest.loaders.binance_historical import _parse_kline

# -------------------- helpers --------------------

def _bar(open_ms: int, price: float = 90_000.0, vol: float = 1.0) -> list:
    """Build a Binance kline array as the API returns it (strings + ints)."""
    p = f"{price:.8f}"
    return [
        open_ms,                 # 0 openTime
        p, p, p, p,              # 1..4 open/high/low/close
        f"{vol:.8f}",            # 5 volume
        open_ms + 59_999,        # 6 closeTime
        "0",                     # 7 quoteAssetVolume
        0,                       # 8 numTrades
        "0", "0", "0",           # 9..11 taker buy stats + ignore
    ]


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> BinanceHistoricalClient:
    """Build a client wired to an httpx.MockTransport."""
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, base_url="https://api.binance.com")
    return BinanceHistoricalClient(http)


def in_memory_db() -> duckdb.DuckDBPyConnection:
    return open_binance_db(":memory:")


# -------------------- _parse_kline --------------------

def test_parse_kline_happy_path() -> None:
    raw = _bar(1_700_000_000_000, price=91_234.56, vol=2.5)
    rec = _parse_kline(raw, "BTCUSDT", "1m")
    assert rec is not None
    assert rec.symbol == "BTCUSDT"
    assert rec.interval == "1m"
    assert rec.open_ms == 1_700_000_000_000
    assert rec.open_price == pytest.approx(91_234.56)
    assert rec.high_price == pytest.approx(91_234.56)
    assert rec.low_price == pytest.approx(91_234.56)
    assert rec.close_price == pytest.approx(91_234.56)
    assert rec.volume == pytest.approx(2.5)


def test_parse_kline_rejects_malformed_short_array() -> None:
    assert _parse_kline([1, "1.0"], "BTCUSDT", "1m") is None


def test_parse_kline_rejects_non_list() -> None:
    assert _parse_kline("not-a-list", "BTCUSDT", "1m") is None
    assert _parse_kline({"foo": "bar"}, "BTCUSDT", "1m") is None


def test_parse_kline_rejects_non_numeric_price() -> None:
    raw = _bar(1, price=90_000.0)
    raw[1] = "abc"  # open is unparseable
    assert _parse_kline(raw, "BTCUSDT", "1m") is None


# -------------------- fetch_page (httpx.MockTransport) --------------------

@pytest.mark.asyncio
async def test_fetch_page_returns_parsed_klines() -> None:
    bars = [_bar(1_700_000_000_000 + i * 60_000, price=90_000 + i) for i in range(3)]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v3/klines"
        assert request.url.params["symbol"] == "BTCUSDT"
        assert request.url.params["interval"] == "1m"
        return httpx.Response(200, json=bars)

    client = make_client(handler)
    page = await client.fetch_page("BTCUSDT", 1_700_000_000_000, 1_700_000_180_000)
    assert len(page) == 3
    assert page[0].open_price == pytest.approx(90_000)
    assert page[2].open_price == pytest.approx(90_002)


@pytest.mark.asyncio
async def test_fetch_page_handles_empty_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = make_client(handler)
    page = await client.fetch_page("BTCUSDT", 1, 2)
    assert page == []


@pytest.mark.asyncio
async def test_fetch_page_skips_malformed_entries() -> None:
    payload = [
        _bar(1, price=90_000),
        ["bad", "data"],         # too short
        _bar(2, price=90_001),
        None,                    # not a list
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        # httpx.Response(json=...) needs a real-json-serializable list.
        return httpx.Response(200, content=json.dumps(payload))

    client = make_client(handler)
    page = await client.fetch_page("BTCUSDT", 1, 2)
    assert len(page) == 2
    assert {p.open_ms for p in page} == {1, 2}


@pytest.mark.asyncio
async def test_fetch_page_rejects_inverted_range() -> None:
    client = make_client(lambda _r: httpx.Response(200, json=[]))
    with pytest.raises(ValueError, match=">"):
        await client.fetch_page("BTCUSDT", 100, 50)


@pytest.mark.asyncio
async def test_fetch_page_rejects_out_of_bounds_limit() -> None:
    client = make_client(lambda _r: httpx.Response(200, json=[]))
    with pytest.raises(ValueError, match="limit"):
        await client.fetch_page("BTCUSDT", 1, 2, limit=0)
    with pytest.raises(ValueError, match="limit"):
        await client.fetch_page("BTCUSDT", 1, 2, limit=1_001)


@pytest.mark.asyncio
async def test_fetch_page_raises_on_http_error() -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"code": -1003, "msg": "Too many requests"})

    client = make_client(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await client.fetch_page("BTCUSDT", 1, 2)


# -------------------- fetch_range (pagination) --------------------

@pytest.mark.asyncio
async def test_fetch_range_paginates_until_short_page() -> None:
    """Two full pages of 3 bars each, then a short page ends pagination."""
    pages = [
        [_bar(1, 90_000), _bar(2, 90_001), _bar(3, 90_002)],
        [_bar(4, 90_003), _bar(5, 90_004), _bar(6, 90_005)],
        [_bar(7, 90_006)],  # short page → stop
    ]
    call_count = {"n": 0}

    def handler(_r: httpx.Request) -> httpx.Response:
        idx = call_count["n"]
        call_count["n"] += 1
        return httpx.Response(200, json=pages[idx] if idx < len(pages) else [])

    client = make_client(handler)
    out = await client.fetch_range(
        "BTCUSDT", 1, 100,
        page_limit=3, request_delay_seconds=0.0,
    )
    assert len(out) == 7
    assert [r.open_ms for r in out] == [1, 2, 3, 4, 5, 6, 7]
    assert call_count["n"] == 3


@pytest.mark.asyncio
async def test_fetch_range_stops_on_empty_page() -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = make_client(handler)
    out = await client.fetch_range("BTCUSDT", 1, 100, request_delay_seconds=0.0)
    assert out == []


@pytest.mark.asyncio
async def test_fetch_range_breaks_loop_on_stale_pagination() -> None:
    """Defensive: if Binance somehow returns a page whose last open_ms is
    not greater than the cursor, the loop must terminate (no infinite spin)."""
    bar = _bar(1, 90_000)

    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[bar, bar, bar])  # same bar repeated

    client = make_client(handler)
    out = await client.fetch_range(
        "BTCUSDT", 1, 100,
        page_limit=3, request_delay_seconds=0.0,
    )
    # Got the first page; loop terminated because last_open <= cursor on second iter.
    assert len(out) == 3


# -------------------- DuckDB cache --------------------

def test_open_binance_db_creates_both_tables() -> None:
    conn = in_memory_db()
    tables = {
        r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
    }
    assert "klines" in tables
    assert "klines_progress" in tables


def test_insert_klines_returns_inserted_count() -> None:
    conn = in_memory_db()
    records = [
        KlineRecord("BTCUSDT", "1m", i, 90_000.0, 90_001.0, 89_999.0, 90_000.5, 1.0)
        for i in range(5)
    ]
    inserted = insert_klines(conn, records)
    assert inserted == 5
    total = conn.execute("SELECT count(*) FROM klines").fetchone()[0]
    assert total == 5


def test_insert_klines_dedupes_on_primary_key() -> None:
    conn = in_memory_db()
    records = [
        KlineRecord("BTCUSDT", "1m", 1, 90_000.0, 90_001.0, 89_999.0, 90_000.5, 1.0),
        KlineRecord("BTCUSDT", "1m", 1, 90_000.0, 90_001.0, 89_999.0, 90_000.5, 1.0),  # dup
    ]
    inserted = insert_klines(conn, records)
    assert inserted == 1  # only the first one lands


def test_insert_klines_empty_input_is_zero() -> None:
    conn = in_memory_db()
    assert insert_klines(conn, []) == 0


def test_get_last_fetched_ms_returns_none_when_missing() -> None:
    conn = in_memory_db()
    assert get_last_fetched_ms(conn, "BTCUSDT", "1m") is None


def test_upsert_progress_inserts_then_updates() -> None:
    conn = in_memory_db()
    upsert_progress(conn, "BTCUSDT", "1m", 100)
    assert get_last_fetched_ms(conn, "BTCUSDT", "1m") == 100
    upsert_progress(conn, "BTCUSDT", "1m", 200)
    assert get_last_fetched_ms(conn, "BTCUSDT", "1m") == 200


def test_read_klines_returns_records_in_time_order() -> None:
    conn = in_memory_db()
    records = [
        KlineRecord("BTCUSDT", "1m", 3, 90_003.0, 90_003.0, 90_003.0, 90_003.0, 1.0),
        KlineRecord("BTCUSDT", "1m", 1, 90_001.0, 90_001.0, 90_001.0, 90_001.0, 1.0),
        KlineRecord("BTCUSDT", "1m", 2, 90_002.0, 90_002.0, 90_002.0, 90_002.0, 1.0),
    ]
    insert_klines(conn, records)
    read = read_klines(conn, "BTCUSDT", 0, 10)
    assert [r.open_ms for r in read] == [1, 2, 3]


def test_read_klines_respects_range_bounds() -> None:
    conn = in_memory_db()
    records = [
        KlineRecord("BTCUSDT", "1m", i, 90_000.0, 90_000.0, 90_000.0, 90_000.0, 1.0)
        for i in range(10)
    ]
    insert_klines(conn, records)
    read = read_klines(conn, "BTCUSDT", 3, 6)
    assert [r.open_ms for r in read] == [3, 4, 5, 6]


def test_read_klines_filters_on_symbol_and_interval() -> None:
    conn = in_memory_db()
    insert_klines(conn, [
        KlineRecord("BTCUSDT", "1m", 1, 90_000.0, 90_000.0, 90_000.0, 90_000.0, 1.0),
        KlineRecord("ETHUSDT", "1m", 2, 3_000.0, 3_000.0, 3_000.0, 3_000.0, 1.0),
        KlineRecord("BTCUSDT", "5m", 3, 90_000.0, 90_000.0, 90_000.0, 90_000.0, 1.0),
    ])
    read = read_klines(conn, "BTCUSDT", 0, 10, interval="1m")
    assert [r.open_ms for r in read] == [1]


# -------------------- fetch_range_to_cache --------------------

@pytest.mark.asyncio
async def test_fetch_range_to_cache_end_to_end() -> None:
    bars = [_bar(i, 90_000.0 + i) for i in range(1, 6)]

    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bars)

    client = make_client(handler)
    conn = in_memory_db()
    inserted = await fetch_range_to_cache(
        client, conn, "BTCUSDT", 1, 5, chunk_ms=None,
    )
    assert inserted == 5
    cached = read_klines(conn, "BTCUSDT", 0, 10)
    assert len(cached) == 5
    assert get_last_fetched_ms(conn, "BTCUSDT", "1m") == 5


@pytest.mark.asyncio
async def test_fetch_range_to_cache_resume_skips_already_fetched() -> None:
    """If progress says last=10, a request starting at 5 should advance to 11."""
    conn = in_memory_db()
    upsert_progress(conn, "BTCUSDT", "1m", 10)

    requested_starts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_starts.append(int(request.url.params["startTime"]))
        return httpx.Response(200, json=[_bar(11, 90_000.0)])

    client = make_client(handler)
    await fetch_range_to_cache(
        client, conn, "BTCUSDT", 5, 20, chunk_ms=None,
    )
    assert requested_starts == [11]


@pytest.mark.asyncio
async def test_fetch_range_to_cache_resume_returns_zero_when_up_to_date() -> None:
    """If progress says last=20 and we ask for [5, 15], no fetch happens."""
    conn = in_memory_db()
    upsert_progress(conn, "BTCUSDT", "1m", 20)

    def handler(_r: httpx.Request) -> httpx.Response:
        pytest.fail("should not have made any HTTP request")

    client = make_client(handler)
    inserted = await fetch_range_to_cache(
        client, conn, "BTCUSDT", 5, 15, chunk_ms=None,
    )
    assert inserted == 0


@pytest.mark.asyncio
async def test_fetch_range_to_cache_resume_disabled_refetches() -> None:
    """resume=False ignores progress; we redo the range."""
    conn = in_memory_db()
    upsert_progress(conn, "BTCUSDT", "1m", 10)

    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[_bar(1, 90_000.0)])

    client = make_client(handler)
    inserted = await fetch_range_to_cache(
        client, conn, "BTCUSDT", 1, 5, chunk_ms=None, resume=False,
    )
    assert inserted == 1  # the record at ms=1 is now in the cache


# -------------------- iter_klines --------------------

def test_iter_klines_streams_all_records_in_order() -> None:
    conn = in_memory_db()
    records = [
        KlineRecord("BTCUSDT", "1m", i, 90_000.0 + i, 90_000.0 + i, 90_000.0 + i, 90_000.0 + i, 1.0)
        for i in range(25)
    ]
    insert_klines(conn, records)
    streamed = list(iter_klines(conn, "BTCUSDT", batch_size=10))
    assert len(streamed) == 25
    assert [r.open_ms for r in streamed] == list(range(25))


def test_iter_klines_handles_empty_cache() -> None:
    conn = in_memory_db()
    streamed = list(iter_klines(conn, "BTCUSDT"))
    assert streamed == []
