from __future__ import annotations

from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from phantom.auth import KalshiSigner
from phantom.kalshi.discovery import (
    MarketCandidate,
    NoActiveMarketsError,
    _candidate_from_dict,
    _parse_cursor,
    _parse_markets,
    find_active_btc_market,
    list_active_markets,
    list_historical_markets,
    list_settled_markets,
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


def _market(
    ticker: str, *, status: str = "active", volume: int = 0, open_interest: int = 0,
) -> dict[str, Any]:
    return {
        "ticker": ticker, "status": status,
        "volume": volume, "open_interest": open_interest,
        "close_time": "2026-12-31T23:59:00Z",
    }


def _mock_markets_response(markets: list[dict]) -> httpx.MockTransport:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"markets": markets})
    return httpx.MockTransport(handler)


# -------------------- _candidate_from_dict --------------------

def test_candidate_from_dict_basic() -> None:
    c = _candidate_from_dict(_market("X", volume=100))
    assert c is not None
    assert c.ticker == "X"
    assert c.status == "active"
    assert c.volume == 100


def test_candidate_from_dict_missing_ticker_returns_none() -> None:
    assert _candidate_from_dict({"status": "active"}) is None


def test_candidate_from_dict_coerces_zero_volume() -> None:
    c = _candidate_from_dict({"ticker": "X", "volume": None})
    assert c is not None
    assert c.volume == 0


def test_candidate_from_dict_floor_strike_default_none() -> None:
    """KXBTC T-prefix records have no floor_strike — field defaults None."""
    c = _candidate_from_dict({"ticker": "X"})
    assert c is not None
    assert c.floor_strike is None


def test_candidate_from_dict_floor_strike_from_kxbtc15m() -> None:
    """KXBTC15M records expose floor_strike; populate from raw dict."""
    c = _candidate_from_dict({
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 78039.08,
        "close_time": "2026-05-16T12:30:00Z",
    })
    assert c is not None
    assert c.floor_strike == 78039.08


def test_candidate_from_dict_floor_strike_zero_and_negative_ignored() -> None:
    """Defensive: zero or negative floor_strike means no usable strike."""
    c_zero = _candidate_from_dict({"ticker": "X", "floor_strike": 0})
    c_neg = _candidate_from_dict({"ticker": "X", "floor_strike": -5.0})
    assert c_zero is not None and c_zero.floor_strike is None
    assert c_neg is not None and c_neg.floor_strike is None


def test_candidate_from_dict_floor_strike_non_numeric_ignored() -> None:
    """Defensive: non-numeric floor_strike stays None rather than raising."""
    c = _candidate_from_dict({"ticker": "X", "floor_strike": "not-a-number"})
    assert c is not None
    assert c.floor_strike is None


def test_candidate_from_dict_b_prefix_populates_cap_and_strike_type() -> None:
    """Sprint 5 Day 7: B-prefix records expose cap_strike + strike_type='between'."""
    c = _candidate_from_dict({
        "ticker": "KXBTC-26MAY1917-B86125",
        "close_time": "2026-05-19T21:00:00Z",
        "floor_strike": 86000.0,
        "cap_strike": 86249.99,
        "strike_type": "between",
    })
    assert c is not None
    assert c.floor_strike == 86000.0
    assert c.cap_strike == 86249.99
    assert c.strike_type == "between"


def test_candidate_from_dict_cap_strike_default_none() -> None:
    """Non-B-prefix records have no cap_strike — field defaults None."""
    c = _candidate_from_dict({"ticker": "X"})
    assert c is not None
    assert c.cap_strike is None
    assert c.strike_type == ""


def test_candidate_from_dict_cap_strike_zero_and_negative_ignored() -> None:
    """Defensive: zero or negative cap_strike means no usable cap."""
    c = _candidate_from_dict({"ticker": "X", "cap_strike": 0})
    assert c is not None
    assert c.cap_strike is None
    c2 = _candidate_from_dict({"ticker": "X", "cap_strike": -1.0})
    assert c2 is not None
    assert c2.cap_strike is None


# -------------------- list_active_markets --------------------

async def test_list_active_filters_out_non_active_status(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([
        _market("A", status="active"),
        _market("B", status="initialized"),
        _market("C", status="active"),
        _market("D", status="settled"),
    ])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cands = await list_active_markets(rest, series_ticker="KXBTC")
    tickers = [c.ticker for c in cands]
    assert tickers == ["A", "C"]


async def test_list_active_returns_empty_on_empty_response(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cands = await list_active_markets(rest, series_ticker="KXBTC")
    assert cands == []


async def test_list_active_tolerates_malformed_market_entries(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([
        "not a dict",  # type: ignore[list-item]
        {"status": "active"},  # missing ticker
        _market("OK"),
    ])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cands = await list_active_markets(rest, series_ticker="KXBTC")
    assert [c.ticker for c in cands] == ["OK"]


# -------------------- find_active_btc_market --------------------

async def test_find_picks_highest_volume_by_default(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([
        _market("LOW", volume=10),
        _market("HIGH", volume=1000),
        _market("MID", volume=100),
    ])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        ticker = await find_active_btc_market(rest)
    assert ticker == "HIGH"


async def test_find_rank_by_open_interest(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([
        _market("A", volume=1000, open_interest=10),
        _market("B", volume=10, open_interest=1000),
    ])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        ticker = await find_active_btc_market(rest, rank_by="open_interest")
    assert ticker == "B"


async def test_find_rank_by_first_preserves_response_order(signer: KalshiSigner) -> None:
    """When all candidates have volume=0 (demo), 'first' returns whichever came back first."""
    transport = _mock_markets_response([
        _market("FIRST", volume=0),
        _market("SECOND", volume=0),
        _market("THIRD", volume=0),
    ])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        ticker = await find_active_btc_market(rest, rank_by="first")
    assert ticker == "FIRST"


async def test_find_raises_when_no_active_markets(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([_market("X", status="settled")])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        with pytest.raises(NoActiveMarketsError):
            await find_active_btc_market(rest)


async def test_find_rejects_unknown_rank_by(signer: KalshiSigner) -> None:
    transport = _mock_markets_response([_market("X")])
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        with pytest.raises(ValueError, match="rank_by"):
            await find_active_btc_market(rest, rank_by="bogus")


def test_market_candidate_is_immutable() -> None:
    c = MarketCandidate(
        ticker="X", status="active", volume=1, open_interest=2, close_time="t",
    )
    with pytest.raises((AttributeError, Exception)):  # frozen dataclass
        c.volume = 99  # type: ignore[misc]


# -------------------- Sprint 4: _parse_markets + _parse_cursor --------------------

def test_parse_markets_handles_list_response() -> None:
    out = _parse_markets({"markets": [
        {"ticker": "A", "status": "settled"},
        {"ticker": "B", "status": "settled"},
    ]})
    assert [c.ticker for c in out] == ["A", "B"]


def test_parse_markets_empty_or_malformed() -> None:
    assert _parse_markets({}) == []
    assert _parse_markets({"markets": "not-a-list"}) == []
    assert _parse_markets({"markets": [None, "string", 42]}) == []  # type: ignore[list-item]
    assert _parse_markets("not-a-dict") == []


def test_parse_cursor_returns_string_or_none() -> None:
    assert _parse_cursor({"cursor": "next-page-token"}) == "next-page-token"
    assert _parse_cursor({"cursor": ""}) is None
    assert _parse_cursor({"cursor": None}) is None
    assert _parse_cursor({}) is None
    assert _parse_cursor("not-a-dict") is None


# -------------------- Sprint 4: list_settled_markets (pagination) --------------------

def _mock_paginated_handler(pages: list[tuple[list[dict], str]]):
    """Return an httpx handler that yields canned (markets, cursor) per call.

    `pages` is a list of (markets_list, cursor_string) tuples. The handler
    returns them in order, regardless of which path/params were requested
    — tests assert on call count/order separately.
    """
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        idx = call_count["n"]
        call_count["n"] += 1
        if idx >= len(pages):
            return httpx.Response(200, json={"markets": [], "cursor": ""})
        markets, cursor = pages[idx]
        return httpx.Response(200, json={"markets": markets, "cursor": cursor})

    handler.call_count = call_count  # type: ignore[attr-defined]
    return handler


async def test_list_settled_markets_single_page(signer: KalshiSigner) -> None:
    handler = _mock_paginated_handler([
        ([_market("A", status="settled"), _market("B", status="settled")], ""),
    ])
    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cands, cursor = await list_settled_markets(rest, series_ticker="KXBTC")
    assert [c.ticker for c in cands] == ["A", "B"]
    assert cursor is None


async def test_list_settled_markets_passes_cursor_param(signer: KalshiSigner) -> None:
    seen_cursors: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cursors.append(request.url.params.get("cursor"))
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        await list_settled_markets(rest, series_ticker="KXBTC", cursor="abc123")
    assert seen_cursors == ["abc123"]


async def test_list_settled_markets_sends_status_settled(signer: KalshiSigner) -> None:
    seen_status: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_status.append(request.url.params.get("status"))
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        await list_settled_markets(rest, series_ticker="KXBTC")
    assert seen_status == ["settled"]


async def test_list_settled_markets_returns_next_cursor(signer: KalshiSigner) -> None:
    handler = _mock_paginated_handler([
        ([_market("A", status="settled")], "page-2-cursor"),
    ])
    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cands, cursor = await list_settled_markets(rest, series_ticker="KXBTC")
    assert cands[0].ticker == "A"
    assert cursor == "page-2-cursor"


async def test_list_settled_markets_passes_timestamp_filters(
    signer: KalshiSigner,
) -> None:
    """Sprint 4 Day 6 hotfix: min_settled_ts + max_settled_ts pushed to API."""
    seen_params: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params["min"] = request.url.params.get("min_settled_ts")
        seen_params["max"] = request.url.params.get("max_settled_ts")
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        await list_settled_markets(
            rest, series_ticker="KXBTC",
            min_settled_ts=1700000000,
            max_settled_ts=1710000000,
        )
    assert seen_params["min"] == "1700000000"
    assert seen_params["max"] == "1710000000"


async def test_list_settled_markets_without_timestamp_filters_omits_params(
    signer: KalshiSigner,
) -> None:
    """Don't send empty/None timestamps as query params."""
    seen_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(",".join(sorted(request.url.params.keys())))
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        await list_settled_markets(rest, series_ticker="KXBTC")
    assert "min_settled_ts" not in seen_keys[0]
    assert "max_settled_ts" not in seen_keys[0]


# -------------------- Sprint 4: list_historical_markets --------------------

async def test_list_historical_markets_targets_correct_path(signer: KalshiSigner) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        await list_historical_markets(rest, series_ticker="KXBTC")
    # KalshiREST prefixes /trade-api/v2 to the path.
    assert any("/historical/markets" in p for p in seen_paths), seen_paths


async def test_list_historical_markets_does_not_send_status_param(
    signer: KalshiSigner,
) -> None:
    """The historical endpoint doesn't filter by status (all markets there
    are settled by definition)."""
    seen_status: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_status.append(request.url.params.get("status"))
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        await list_historical_markets(rest, series_ticker="KXBTC")
    assert seen_status == [None]


async def test_list_historical_markets_returns_candidates_and_cursor(
    signer: KalshiSigner,
) -> None:
    handler = _mock_paginated_handler([
        ([_market("OLD-1", status="settled"), _market("OLD-2", status="settled")],
         "next-cursor"),
    ])
    transport = httpx.MockTransport(handler)
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        cands, cursor = await list_historical_markets(rest, series_ticker="KXBTC")
    assert [c.ticker for c in cands] == ["OLD-1", "OLD-2"]
    assert cursor == "next-cursor"
