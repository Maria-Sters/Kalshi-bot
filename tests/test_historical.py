from __future__ import annotations

from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from phantom.auth import KalshiSigner
from phantom.kalshi.historical import (
    DEFAULT_CUTOFF_DAYS,
    HistoricalRouter,
    Trade,
    _dedupe_trades,
    _parse_trade,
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
