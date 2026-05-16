from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from phantom.auth import KalshiSigner
from phantom.kalshi.historical import (
    DEFAULT_CUTOFF_DAYS,
    HistoricalCutoff,
    HistoricalMarketsRouter,
    HistoricalRouter,
    Trade,
    _dedupe_trades,
    _parse_trade,
    _parse_ts_to_ms,
    get_historical_cutoff,
)
from phantom.kalshi.rest import KalshiREST


@pytest.fixture(scope="module")
def signer() -> KalshiSigner:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return KalshiSigner("kid", pem)


# Make-trade helpers for different endpoint shapes

def _live_trade(
    *, ticker: str = "M", yes_price: int = 50, count: int = 1,
    created_time: str = "2026-05-14T17:00:00Z", side: str = "yes",
) -> dict:
    return {
        "ticker": ticker, "yes_price": yes_price, "count": count,
        "created_time": created_time, "taker_side": side,
    }


def _historical_trade(
    *, ticker: str = "M", price: int = 50, count: int = 1,
    ts_ms: int = 1715702400000, side: str = "yes",
) -> dict:
    return {
        "ticker": ticker, "price": price, "count": count,
        "ts_ms": ts_ms, "side": side,
    }


def _current_kalshi_trade(
    *, ticker: str = "M", yes_price_dollars: str = "0.4500",
    no_price_dollars: str = "0.5500", count_fp: str = "52.00",
    created_time: str = "2026-05-15T13:00:59.935573Z", side: str = "yes",
) -> dict:
    """Helper producing the current Kalshi `/markets/trades` response shape.

    Field names and types match a real captured response from prod
    (Sprint 4 Day 9+, 2026-05-15). Use this to regress against future
    schema drift.
    """
    return {
        "ticker": ticker,
        "trade_id": "632aff65-94da-6657-fd1b-a9191ec771d9",
        "created_time": created_time,
        "yes_price_dollars": yes_price_dollars,
        "no_price_dollars": no_price_dollars,
        "count_fp": count_fp,
        "taker_side": side,
        "taker_book_side": "bid",
        "taker_outcome_side": side,
    }


# -------------------- _parse_trade --------------------

def test_parse_live_trade_shape() -> None:
    t = _parse_trade(_live_trade(), "M")
    assert t is not None
    assert t.ticker == "M"
    assert t.price_cents == 50
    assert t.count == 1
    assert t.taker_side == "yes"
    assert t.ts_ms > 0


def test_parse_historical_trade_shape() -> None:
    t = _parse_trade(_historical_trade(), "M")
    assert t is not None
    assert t.ts_ms == 1715702400000
    assert t.price_cents == 50


def test_parse_trade_uses_default_ticker_when_absent() -> None:
    raw = {"yes_price": 30, "count": 1, "ts_ms": 1, "taker_side": "yes"}
    t = _parse_trade(raw, "FALLBACK")
    assert t is not None
    assert t.ticker == "FALLBACK"


def test_parse_trade_derives_yes_price_from_no_price() -> None:
    """A trade reporting no_price=70 implies yes_price=30."""
    raw = {"ticker": "M", "no_price": 70, "count": 1, "ts_ms": 1, "side": "no"}
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.price_cents == 30


def test_parse_trade_missing_price_returns_none() -> None:
    raw = {"ticker": "M", "count": 1, "ts_ms": 1}
    assert _parse_trade(raw, "M") is None


def test_parse_trade_missing_timestamp_returns_none() -> None:
    raw = {"ticker": "M", "yes_price": 50, "count": 1}
    assert _parse_trade(raw, "M") is None


def test_parse_trade_invalid_iso_timestamp_returns_none() -> None:
    raw = {"ticker": "M", "yes_price": 50, "count": 1, "created_time": "not-a-date"}
    assert _parse_trade(raw, "M") is None


def test_parse_trade_normalizes_unexpected_side_to_yes() -> None:
    raw = {"ticker": "M", "yes_price": 50, "count": 1, "ts_ms": 1, "side": "bogus"}
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.taker_side == "yes"


# -------------------- Sprint 4 Day 9+: decimal-dollars schema --------------------

def test_parse_current_kalshi_trade_shape_dollars_strings_to_cents() -> None:
    """Headline regression: a real captured prod trade dict parses correctly.

    Locks down the dollars-to-cents conversion ("0.4500" -> 45) and the
    count_fp string-to-int conversion ("52.00" -> 52). If Kalshi rotates
    the schema again, this test fails and we catch it before another
    silent zero-trade backfill.
    """
    raw = _current_kalshi_trade(
        ticker="KXMLBGAME-26MAY151910CINCLE-CIN",
        yes_price_dollars="0.4500",
        no_price_dollars="0.5500",
        count_fp="52.00",
        side="yes",
    )
    t = _parse_trade(raw, "FALLBACK")
    assert t is not None
    assert t.ticker == "KXMLBGAME-26MAY151910CINCLE-CIN"
    assert t.price_cents == 45    # "0.4500" * 100 = 45
    assert t.count == 52          # int(float("52.00")) = 52
    assert t.taker_side == "yes"
    # Timestamp: 2026-05-15T13:00:59.935573Z -> millisecond precision preserved.
    assert t.ts_ms == 1778850059935


def test_parse_current_schema_derives_price_from_no_price_dollars() -> None:
    """When yes_price_dollars is absent, derive from no_price_dollars.

    Sell-side trades (taker hit the no-side bid) can report only the
    no_price_dollars field; parser must compute yes = 100 - no.
    """
    raw = {
        "ticker": "M",
        "no_price_dollars": "0.5500",
        "count_fp": "1.00",
        "created_time": "2026-05-15T13:00:00Z",
        "taker_side": "yes",
    }
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.price_cents == 45    # 100 - round(0.55 * 100) = 100 - 55 = 45


def test_parse_yes_price_dollars_takes_precedence_over_legacy_yes_price() -> None:
    """Lookup order: new `_dollars` field beats legacy `yes_price` if both present.

    Edge case for any payload that includes both shapes during a schema
    transition window — the new field is authoritative.
    """
    raw = {
        "ticker": "M",
        "yes_price_dollars": "0.7000",  # new — should win
        "yes_price": 30,                # legacy — should be ignored
        "count_fp": "5.00",
        "created_time": "2026-05-15T13:00:00Z",
        "taker_side": "yes",
    }
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.price_cents == 70    # NOT 30


def test_parse_count_fp_takes_precedence_over_legacy_count() -> None:
    """Same precedence for count: count_fp beats legacy count."""
    raw = {
        "ticker": "M",
        "yes_price_dollars": "0.5000",
        "count_fp": "7.00",   # new — should win
        "count": 999,         # legacy — should be ignored
        "created_time": "2026-05-15T13:00:00Z",
        "taker_side": "yes",
    }
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.count == 7    # NOT 999


def test_parse_current_schema_falls_back_to_legacy_when_dollars_unparseable() -> None:
    """If `yes_price_dollars` is present but malformed, fall through to legacy.

    Defensive: a value like `"N/A"` or `""` shouldn't crash; the parser
    should try the next field in the lookup chain.
    """
    raw = {
        "ticker": "M",
        "yes_price_dollars": "not-a-number",  # malformed — should fall through
        "yes_price": 30,                       # legacy — should be used as fallback
        "count_fp": "5.00",
        "created_time": "2026-05-15T13:00:00Z",
        "taker_side": "yes",
    }
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.price_cents == 30    # legacy fallback kicked in


def test_parse_count_fp_with_decimal_value_truncates_to_int() -> None:
    """Kalshi reports `count_fp` as a decimal string even for whole counts.

    The "fp" suffix suggests floating-point — could in principle carry
    fractional contracts. For now we truncate to int (matches Trade.count
    being `int`). If Kalshi ever ships partial-contract trades, this test
    will fail and force a schema decision.
    """
    raw = _current_kalshi_trade(count_fp="100.50")
    t = _parse_trade(raw, "M")
    assert t is not None
    assert t.count == 100    # int(float("100.50")) = 100


# -------------------- _dedupe_trades --------------------

def test_dedupe_removes_exact_duplicates() -> None:
    a = Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes")
    b = Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes")
    assert _dedupe_trades([a, b]) == [a]


def test_dedupe_preserves_distinct_trades() -> None:
    a = Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes")
    b = Trade(ticker="M", ts_ms=2, price_cents=50, count=1, taker_side="yes")
    assert _dedupe_trades([a, b]) == [a, b]


def test_dedupe_preserves_first_occurrence_order() -> None:
    a = Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes")
    b = Trade(ticker="M", ts_ms=2, price_cents=51, count=1, taker_side="yes")
    c = Trade(ticker="M", ts_ms=1, price_cents=50, count=1, taker_side="yes")
    assert _dedupe_trades([a, b, c]) == [a, b]


# -------------------- HistoricalRouter routing --------------------

NOW_S = 1_730_000_000.0   # roughly Oct 2024 (matters only for relative cutoff)
NOW_MS = int(NOW_S * 1000)


def _clock() -> float:
    return NOW_S


def _mock_router(
    response_for_path: dict[str, Any],
    signer: KalshiSigner,
) -> tuple[HistoricalRouter, list[httpx.Request]]:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        # Match suffix path (after /trade-api/v2)
        for key, body in response_for_path.items():
            if request.url.path.endswith(key):
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    rest = KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    )
    router = HistoricalRouter(rest, clock=_clock)
    return router, captured


async def test_router_uses_historical_only_for_old_range(signer: KalshiSigner) -> None:
    """Range ending >90 days ago hits /historical/trades only."""
    router, captured = _mock_router(
        {"/historical/trades": {"trades": [_historical_trade(ts_ms=1)]}},
        signer,
    )
    async with router._rest:
        # 200 days ago
        end = NOW_MS - (200 * 86400 * 1000)
        start = end - (86400 * 1000)
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 1
    paths = [str(r.url.path) for r in captured]
    assert any("historical" in p for p in paths)
    assert not any(p.endswith("/markets/trades") for p in paths)


async def test_router_uses_live_only_for_recent_range(signer: KalshiSigner) -> None:
    """Range starting within last 90 days hits /markets/trades only."""
    router, captured = _mock_router(
        {"/markets/trades": {"trades": [_live_trade()]}},
        signer,
    )
    async with router._rest:
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 1
    paths = [str(r.url.path) for r in captured]
    assert any(p.endswith("/markets/trades") for p in paths)
    assert not any("historical" in p for p in paths)


async def test_router_straddle_queries_both_endpoints_and_dedupes(
    signer: KalshiSigner,
) -> None:
    """Range straddling the cutoff calls both endpoints; overlap deduped."""
    # Same trade returned by both endpoints — should appear once.
    shared = _historical_trade(ts_ms=NOW_MS - (90 * 86400 * 1000))
    router, captured = _mock_router(
        {
            "/historical/trades": {"trades": [shared]},
            "/markets/trades": {"trades": [shared]},
        },
        signer,
    )
    async with router._rest:
        start = NOW_MS - (180 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 1  # deduped
    paths = [str(r.url.path) for r in captured]
    assert any("historical" in p for p in paths)
    assert any(p.endswith("/markets/trades") for p in paths)


async def test_router_rejects_inverted_range(signer: KalshiSigner) -> None:
    router, _ = _mock_router({"/historical/trades": {"trades": []}}, signer)
    async with router._rest:
        with pytest.raises(ValueError, match=r"start_ms.*end_ms"):
            await router.get_trades("M", 1000, 500)


async def test_router_handles_endpoint_failure_gracefully(signer: KalshiSigner) -> None:
    """A 404 or 500 from one endpoint returns empty trades, doesn't raise."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "server error"})

    transport = httpx.MockTransport(handler)
    rest = KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    )
    router = HistoricalRouter(rest, clock=_clock)
    async with rest:
        trades = await router.get_trades(
            "M", NOW_MS - (30 * 86400 * 1000), NOW_MS,
        )
    assert trades == []


def test_router_default_cutoff_is_90_days() -> None:
    assert DEFAULT_CUTOFF_DAYS == 90


def test_router_invalid_cutoff_rejected(signer: KalshiSigner) -> None:
    rest = KalshiREST("https://demo-api.kalshi.co/trade-api/v2", signer)
    with pytest.raises(ValueError, match="cutoff_days"):
        HistoricalRouter(rest, cutoff_days=0)


def test_router_cutoff_ms_uses_injected_clock(signer: KalshiSigner) -> None:
    rest = KalshiREST("https://demo-api.kalshi.co/trade-api/v2", signer)
    router = HistoricalRouter(rest, cutoff_days=90, clock=lambda: 1_000_000.0)
    expected = int((1_000_000.0 - 90 * 86400) * 1000)
    assert router.cutoff_ms() == expected


# -------------------- Sprint 4: _parse_ts_to_ms --------------------

def _expected_ms(iso: str) -> int:
    """Reference parse for test expectations."""
    from datetime import datetime
    s = iso[:-1] + "+00:00" if iso.endswith("Z") else iso
    return int(datetime.fromisoformat(s).timestamp() * 1000)


def test_parse_ts_to_ms_handles_iso_string() -> None:
    iso = "2026-05-14T17:00:00Z"
    assert _parse_ts_to_ms(iso) == _expected_ms(iso)


def test_parse_ts_to_ms_handles_ms_integer() -> None:
    """Values > 1e12 are assumed to be ms already."""
    assert _parse_ts_to_ms(1779296400000) == 1779296400000


def test_parse_ts_to_ms_handles_seconds_float() -> None:
    """Values < 1e12 are assumed to be seconds; multiplied to ms."""
    assert _parse_ts_to_ms(1779296400.0) == 1779296400000


def test_parse_ts_to_ms_handles_iso_with_offset() -> None:
    iso = "2026-05-14T17:00:00+00:00"
    assert _parse_ts_to_ms(iso) == _expected_ms(iso)


def test_parse_ts_to_ms_returns_zero_on_garbage() -> None:
    assert _parse_ts_to_ms("not-a-date") == 0
    assert _parse_ts_to_ms(None) == 0
    assert _parse_ts_to_ms([1, 2, 3]) == 0


# -------------------- Sprint 4: get_historical_cutoff --------------------

async def test_get_historical_cutoff_parses_response(signer: KalshiSigner) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "market_settled_ts": "2026-02-13T00:00:00Z",
            "trades_created_ts": "2026-02-13T00:00:00Z",
        })

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cutoff = await get_historical_cutoff(rest)
    assert isinstance(cutoff, HistoricalCutoff)
    # 2026-02-13T00:00:00Z = 1770940800000 ms
    assert cutoff.market_settled_ms == 1770940800000
    assert cutoff.trades_created_ms == 1770940800000


async def test_get_historical_cutoff_handles_malformed_response(
    signer: KalshiSigner,
) -> None:
    """Defensive: server returns 200 with garbage body; we get zeros, not crash."""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"foo": "bar"})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cutoff = await get_historical_cutoff(rest)
    assert cutoff.market_settled_ms == 0
    assert cutoff.trades_created_ms == 0


# -------------------- Sprint 4: HistoricalMarketsRouter --------------------

def _markets_response(
    markets: list[dict[str, Any]], cursor: str = "",
) -> dict[str, Any]:
    return {"markets": markets, "cursor": cursor}


def _market_dict(ticker: str, status: str = "settled") -> dict[str, Any]:
    return {
        "ticker": ticker, "status": status,
        "volume": 0, "open_interest": 0,
        "close_time": "2026-04-01T17:00:00Z",
    }


async def test_router_walks_settled_then_historical_pages(signer: KalshiSigner) -> None:
    """Sources are paginated; both have to be exhausted; results dedupe by ticker."""
    # 4 calls expected total:
    #   1. /markets?status=settled cursor=None  → page 1 with cursor "p2"
    #   2. /markets?status=settled cursor=p2    → final page (cursor "")
    #   3. /historical/markets cursor=None      → page 1 with cursor "h2"
    #   4. /historical/markets cursor=h2        → final page (cursor "")
    seen_paths: list[str] = []
    responses = iter([
        _markets_response([_market_dict("R1"), _market_dict("R2")], cursor="p2"),
        _markets_response([_market_dict("R3")], cursor=""),
        _markets_response([_market_dict("H1"), _market_dict("H2")], cursor="h2"),
        _markets_response([_market_dict("H3")], cursor=""),
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json=next(responses))

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalMarketsRouter(rest)
        all_settled = await router.list_all_settled("KXBTC")

    # All 6 unique tickers in order: recent first, then historical.
    assert [c.ticker for c in all_settled] == ["R1", "R2", "R3", "H1", "H2", "H3"]
    # 2 calls to /markets (recent, NOT /historical/markets) + 2 to /historical/markets.
    recent_calls = sum(1 for p in seen_paths if p.endswith("/markets") and "/historical/" not in p)
    historical_calls = sum(1 for p in seen_paths if "/historical/markets" in p)
    assert recent_calls == 2
    assert historical_calls == 2


async def test_router_dedupes_tickers_appearing_in_both_sources(
    signer: KalshiSigner,
) -> None:
    """If a ticker shows up in both /markets?status=settled and
    /historical/markets (e.g., during a cutoff-rotation window), we dedupe."""
    responses = iter([
        _markets_response([_market_dict("OVERLAP"), _market_dict("RECENT-ONLY")], ""),
        _markets_response([_market_dict("OVERLAP"), _market_dict("OLD-ONLY")], ""),
    ])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalMarketsRouter(rest)
        out = await router.list_all_settled("KXBTC")

    tickers = [c.ticker for c in out]
    assert sorted(tickers) == ["OLD-ONLY", "OVERLAP", "RECENT-ONLY"]
    # OVERLAP appears in both responses but only once in output.
    assert tickers.count("OVERLAP") == 1
    # Order preserves "recent first" insertion: OVERLAP appears before OLD-ONLY.
    assert tickers.index("OVERLAP") < tickers.index("OLD-ONLY")


async def test_router_handles_empty_series(signer: KalshiSigner) -> None:
    responses = iter([
        _markets_response([], ""),
        _markets_response([], ""),
    ])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalMarketsRouter(rest)
        out = await router.list_all_settled("KXBTC-NOSUCH")
    assert out == []


# -------------------- Sprint 4 Day 6 hotfix: timestamp filter --------------------

async def test_router_pushes_timestamp_filter_to_settled_source(
    signer: KalshiSigner,
) -> None:
    """min/max_settled_ts must reach the /markets?status=settled query."""
    seen_min: list[str | None] = []
    seen_max: list[str | None] = []
    responses = iter([
        _markets_response([], ""),  # settled source (paginated through)
        _markets_response([], ""),  # historical source
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        seen_min.append(request.url.params.get("min_settled_ts"))
        seen_max.append(request.url.params.get("max_settled_ts"))
        return httpx.Response(200, json=next(responses))

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalMarketsRouter(rest)
        await router.list_all_settled(
            "KXBTC",
            min_settled_ts=1700000000,
            max_settled_ts=1710000000,
        )
    # First call (settled source) carries the timestamps; second
    # (historical source) does NOT (the endpoint doesn't support them).
    assert seen_min[0] == "1700000000"
    assert seen_max[0] == "1710000000"
    assert seen_min[1] is None
    assert seen_max[1] is None


async def test_router_filters_historical_source_client_side(
    signer: KalshiSigner,
) -> None:
    """/historical/markets returns everything; client-side filter applies."""
    # Settled source: empty (today's markets all outside the range).
    # Historical source: 3 markets, only 1 within the range.
    in_range = {
        "ticker": "IN", "status": "settled",
        "volume": 0, "open_interest": 0,
        "close_time": "2025-12-15T00:00:00Z",  # in range
    }
    too_old = {
        "ticker": "OLD", "status": "settled",
        "volume": 0, "open_interest": 0,
        "close_time": "2024-01-01T00:00:00Z",  # before min
    }
    too_new = {
        "ticker": "NEW", "status": "settled",
        "volume": 0, "open_interest": 0,
        "close_time": "2027-01-01T00:00:00Z",  # after max
    }
    responses = iter([
        _markets_response([], ""),  # settled source empty
        _markets_response([in_range, too_old, too_new], ""),  # historical source
    ])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    transport = httpx.MockTransport(handler)
    # Range: Dec 1 2025 → Dec 31 2025 (only "IN" matches).
    min_ts = int(datetime(2025, 12, 1, tzinfo=UTC).timestamp())
    max_ts = int(datetime(2025, 12, 31, tzinfo=UTC).timestamp())
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalMarketsRouter(rest)
        out = await router.list_all_settled(
            "KXBTC", min_settled_ts=min_ts, max_settled_ts=max_ts,
        )
    assert [c.ticker for c in out] == ["IN"]


# -----------------------------------------------------------------------------
# Sprint 5 follow-up: cursor pagination on /markets/trades + /historical/trades
# -----------------------------------------------------------------------------


def _paginated_handler(
    path: str,
    pages: list[dict[str, Any]],
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """Mock that walks through `pages` in order, matched by cursor on `path`.

    Page i returns `pages[i]`. Each page should set its "cursor" field to
    a non-empty string to advance, and "" (or omit) on the last page. The
    client is expected to thread cursor[i] -> page[i+1].
    """
    captured: list[httpx.Request] = []
    state: dict[str, int] = {"next_page": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if not request.url.path.endswith(path):
            return httpx.Response(404, json={"error": "not found"})
        # The client sets a `cursor` query param on requests 2..N. We
        # don't validate the value here — just serve the next page in
        # sequence. The cursor's actual value is the mock's contract
        # with the client, which we check in the dedicated cursor-threading
        # test below.
        idx = state["next_page"]
        if idx >= len(pages):
            return httpx.Response(200, json={"trades": [], "cursor": ""})
        state["next_page"] = idx + 1
        return httpx.Response(200, json=pages[idx])

    return httpx.MockTransport(handler), captured


async def test_pagination_walks_until_cursor_empty(signer: KalshiSigner) -> None:
    """Multi-page /markets/trades response is fully drained."""
    # Build 3 pages with distinct trades (distinct created_times so the
    # backfill's downstream dedupe doesn't collapse them across pages).
    pages: list[dict[str, Any]] = []
    for page_idx in range(3):
        trades = [
            _live_trade(
                count=page_idx * 100 + k + 1,
                created_time=f"2026-05-14T17:00:{page_idx:02d}.{k:03d}Z",
            )
            for k in range(3 if page_idx < 2 else 2)
        ]
        cursor = "p" + str(page_idx + 2) if page_idx < 2 else ""
        pages.append({"trades": trades, "cursor": cursor})

    transport, captured = _paginated_handler("/markets/trades", pages)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    # 3 + 3 + 2 = 8 across all pages.
    assert len(trades) == 8
    # Exactly 3 HTTP calls: page1 (no cursor), page2 (cursor=p2), page3 (cursor=p3).
    assert len(captured) == 3
    # Page 1 has no cursor; pages 2-3 do.
    cursors = [
        dict(httpx.QueryParams(r.url.query.decode())).get("cursor")
        for r in captured
    ]
    assert cursors == [None, "p2", "p3"]


async def test_pagination_stops_when_no_more_cursor(signer: KalshiSigner) -> None:
    """Single-page response (cursor='' or absent) returns immediately, no
    spurious follow-up calls."""
    pages = [{"trades": [_live_trade()], "cursor": ""}]
    transport, captured = _paginated_handler("/markets/trades", pages)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 1
    assert len(captured) == 1


async def test_pagination_handles_missing_cursor_field(signer: KalshiSigner) -> None:
    """If the server omits `cursor` entirely on the last page, terminate."""
    pages = [{"trades": [_live_trade()]}]  # no cursor key
    transport, captured = _paginated_handler("/markets/trades", pages)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 1
    assert len(captured) == 1


async def test_pagination_returns_partial_on_mid_stream_error(
    signer: KalshiSigner,
) -> None:
    """When page 2 errors, return page-1 trades + log the error. Don't crash."""
    state = {"count": 0}
    page1 = {"trades": [_live_trade(count=k + 1) for k in range(3)], "cursor": "p2"}

    def handler(request: httpx.Request) -> httpx.Response:
        state["count"] += 1
        if state["count"] == 1:
            return httpx.Response(200, json=page1)
        return httpx.Response(500, json={"error": "boom"})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    # Page 1's trades survive; page 2's failure logged.
    assert len(trades) == 3
    assert state["count"] >= 2  # page 1 + at least one failed retry


async def test_pagination_stops_at_max_pages_cap(signer: KalshiSigner) -> None:
    """A misbehaving server that always returns a fresh cursor still terminates."""
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        # Always advertise more pages — only the page cap stops us.
        return httpx.Response(200, json={
            "trades": [_live_trade(
                count=call_count["n"],
                created_time=f"2026-05-14T17:{call_count['n']:02d}:00Z",
            )],
            "cursor": f"page{call_count['n']}",
        })

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    # The cap is 20 pages (see _MAX_PAGES_PER_CHUNK).
    assert call_count["n"] == 20
    assert len(trades) == 20  # one trade per page in this mock


async def test_pagination_terminates_on_empty_page_with_cursor(
    signer: KalshiSigner,
) -> None:
    """Defensive: server returns cursor='next' but trades=[] — don't loop forever."""
    page1 = {"trades": [_live_trade()], "cursor": "p2"}
    page2 = {"trades": [], "cursor": "p3"}  # empty page but still claims more
    pages = [page1, page2]
    transport, captured = _paginated_handler("/markets/trades", pages)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        start = NOW_MS - (30 * 86400 * 1000)
        end = NOW_MS
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 1
    # Two calls: page 1 + page 2 (which returns empty and stops).
    assert len(captured) == 2


async def test_historical_endpoint_also_paginates(signer: KalshiSigner) -> None:
    """The same pagination logic applies to /historical/trades for >90-day-old data."""
    pages = [
        {"trades": [_historical_trade(ts_ms=1, count=k + 1) for k in range(2)],
         "cursor": "h2"},
        {"trades": [_historical_trade(ts_ms=2, count=10 + k) for k in range(3)],
         "cursor": ""},
    ]
    transport, captured = _paginated_handler("/historical/trades", pages)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        router = HistoricalRouter(rest, clock=_clock)
        # Range fully in historical territory (>90 days ago).
        end = NOW_MS - (200 * 86400 * 1000)
        start = end - (86400 * 1000)
        trades = await router.get_trades("M", start, end)
    assert len(trades) == 5
    assert len(captured) == 2
