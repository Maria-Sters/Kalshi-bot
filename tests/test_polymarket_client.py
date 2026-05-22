"""Tests for polymarket_swarm.client.

Uses httpx.MockTransport with fixtures shaped like the real Gamma API
(verified live 2026-05-21): `/markets` returns a JSON list, `/markets/{id}`
a single object, and outcomes/outcomePrices/clobTokenIds are JSON-encoded
STRINGS. No network.
"""
from __future__ import annotations

from typing import Any

import httpx

from polymarket_swarm.client import PolymarketClient, parse_market
from polymarket_swarm.models import BinaryMarket


def _row(
    *,
    market_id: str = "703258",
    question: str = "Will X happen?",
    slug: str = "will-x",
    outcomes: str = '["Yes", "No"]',
    prices: str = '["0.0185", "0.9815"]',
    tokens: str = '["111", "222"]',
    volume: float = 6.2e7,
    liquidity: float = 9.9e5,
    active: bool = True,
    closed: bool = False,
    end: str = "2026-12-31T00:00:00Z",
) -> dict[str, Any]:
    """A Gamma market row with the real (JSON-string) field encoding."""
    return {
        "id": market_id,
        "question": question,
        "slug": slug,
        "outcomes": outcomes,
        "outcomePrices": prices,
        "clobTokenIds": tokens,
        "volumeNum": volume,
        "liquidityNum": liquidity,
        "active": active,
        "closed": closed,
        "endDate": end,
    }


def _client(handler) -> PolymarketClient:
    transport = httpx.MockTransport(handler)
    return PolymarketClient(http_client=httpx.AsyncClient(transport=transport))


# -------------------- parse_market (pure) --------------------


def test_parse_market_binary_decodes_json_string_fields() -> None:
    m = parse_market(_row())
    assert isinstance(m, BinaryMarket)
    assert m.market_id == "703258"
    assert abs(m.yes_price - 0.0185) < 1e-9
    assert abs(m.no_price - 0.9815) < 1e-9
    assert m.yes_token_id == "111"
    assert m.no_token_id == "222"
    assert m.volume_usd == 6.2e7
    assert m.liquidity_usd == 9.9e5
    assert m.end_date_iso == "2026-12-31T00:00:00Z"
    # Polymarket price IS the implied probability.
    assert m.implied_probability == m.yes_price


def test_parse_market_maps_yes_no_by_label_not_position() -> None:
    """Outcomes listed NO-first must still map prices/tokens by label."""
    m = parse_market(_row(
        outcomes='["No", "Yes"]',
        prices='["0.70", "0.30"]',
        tokens='["NO_TOK", "YES_TOK"]',
    ))
    assert m is not None
    assert abs(m.yes_price - 0.30) < 1e-9   # the price aligned with "Yes"
    assert abs(m.no_price - 0.70) < 1e-9
    assert m.yes_token_id == "YES_TOK"
    assert m.no_token_id == "NO_TOK"


def test_parse_market_non_binary_returns_none() -> None:
    assert parse_market(_row(outcomes='["A", "B", "C"]')) is None


def test_parse_market_missing_id_returns_none() -> None:
    assert parse_market(_row(market_id="")) is None


def test_parse_market_price_length_mismatch_returns_none() -> None:
    # Two outcomes but only one price -> the YES/NO index is out of range.
    assert parse_market(_row(prices='["0.5"]')) is None


def test_parse_market_non_dict_returns_none() -> None:
    assert parse_market("nope") is None  # type: ignore[arg-type]


# -------------------- fetch_active_markets --------------------


def test_fetch_active_markets_parses_filters_and_queries() -> None:
    import asyncio

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=[
            _row(market_id="A", liquidity=50_000.0),            # keep
            _row(market_id="B", outcomes='["A","B","C"]'),       # drop: non-binary
            _row(market_id="C", liquidity=100.0),                # drop: thin
            _row(market_id="D", active=False),                   # drop: inactive
        ])

    client = _client(handler)
    markets = asyncio.run(client.fetch_active_markets(limit=10, min_liquidity_usd=1_000.0))
    assert [m.market_id for m in markets] == ["A"]
    assert seen["path"] == "/markets"
    assert seen["params"]["active"] == "true"
    assert seen["params"]["closed"] == "false"
    assert seen["params"]["limit"] == "10"
    assert seen["params"]["order"] == "volumeNum"


def test_fetch_active_markets_empty_on_non_list() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "unexpected"})

    assert asyncio.run(_client(handler).fetch_active_markets()) == []


def test_fetch_active_markets_price_band_filter() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[
            _row(market_id="LONG", prices='["0.01", "0.99"]'),  # drop: longshot
            _row(market_id="MID", prices='["0.50", "0.50"]'),   # keep
            _row(market_id="LOCK", prices='["0.99", "0.01"]'),  # drop: near-lock
        ])

    markets = asyncio.run(
        _client(handler).fetch_active_markets(min_yes_price=0.15, max_yes_price=0.85)
    )
    assert [m.market_id for m in markets] == ["MID"]


def test_fetch_active_markets_band_defaults_are_noop() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[
            _row(market_id="LONG", prices='["0.01", "0.99"]'),
            _row(market_id="MID", prices='["0.50", "0.50"]'),
        ])

    # No band args -> default 0..1 -> keep both.
    markets = asyncio.run(_client(handler).fetch_active_markets())
    assert {m.market_id for m in markets} == {"LONG", "MID"}


def test_fetch_active_markets_topic_filter() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[
            _row(market_id="IRAN", question="Will the U.S. invade Iran?",
                 slug="us-invade-iran", prices='["0.30", "0.70"]'),
            _row(market_id="BTC", question="Will Bitcoin hit $100k?",
                 slug="bitcoin-100k", prices='["0.40", "0.60"]'),
            _row(market_id="SLUGONLY", question="Will the index rise?",
                 slug="crypto-index", prices='["0.50", "0.50"]'),
        ])

    client = _client(handler)
    # matches the question (case-insensitive)
    iran = asyncio.run(client.fetch_active_markets(topic="iran"))
    assert [m.market_id for m in iran] == ["IRAN"]
    # matches the slug even when the question lacks it; case-insensitive
    crypto = asyncio.run(_client(handler).fetch_active_markets(topic="CRYPTO"))
    assert [m.market_id for m in crypto] == ["SLUGONLY"]
    # no topic -> no niche filter
    allm = asyncio.run(_client(handler).fetch_active_markets())
    assert {m.market_id for m in allm} == {"IRAN", "BTC", "SLUGONLY"}


# -------------------- fetch_market --------------------


def test_fetch_market_returns_binary_from_single_object() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/markets/703258"
        return httpx.Response(200, json=_row(market_id="703258"))

    m = asyncio.run(_client(handler).fetch_market("703258"))
    assert m is not None
    assert m.market_id == "703258"


def test_fetch_market_404_returns_none() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={})

    assert asyncio.run(_client(handler).fetch_market("999")) is None


def test_fetch_market_closed_returns_none() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_row(closed=True))

    assert asyncio.run(_client(handler).fetch_market("703258")) is None


# -------------------- lifecycle --------------------


def test_aclose_does_not_close_injected_client() -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = PolymarketClient(http_client=http)
    asyncio.run(client.aclose())
    assert http.is_closed is False  # injected client is the caller's to close


def test_default_client_owns_its_http() -> None:
    client = PolymarketClient()
    assert client._owns_client is True
