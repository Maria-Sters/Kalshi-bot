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
    find_active_btc_market,
    list_active_markets,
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
