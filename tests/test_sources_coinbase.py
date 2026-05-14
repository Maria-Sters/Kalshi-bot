from __future__ import annotations

import asyncio
import json

import pytest

from phantom.signals import SourceHealth
from phantom.sources.coinbase import (
    CoinbaseTickerStream,
    parse_coinbase_ticker,
)
from tests.fixtures.fake_pricing_ws import FakePricingWS, factory

# -------------------- parser --------------------

def test_parse_ticker_basic() -> None:
    s = parse_coinbase_ticker(
        {
            "type": "ticker", "product_id": "BTC-USD",
            "best_bid": "90000.0", "best_ask": "90100.0",
            "price": "90050.0",
        },
        clock=lambda: 100.0,
    )
    assert s is not None
    assert s.price == 90050.0
    assert s.ts == 100.0
    assert s.source_name == "coinbase"


def test_parse_ticker_ignores_non_ticker_messages() -> None:
    """Coinbase sends 'subscriptions' acks and 'heartbeat' messages."""
    assert parse_coinbase_ticker({"type": "subscriptions"}) is None
    assert parse_coinbase_ticker({"type": "heartbeat"}) is None
    assert parse_coinbase_ticker({}) is None  # no type at all


def test_parse_ticker_falls_back_to_price_when_bid_ask_missing() -> None:
    s = parse_coinbase_ticker(
        {"type": "ticker", "price": "100.5"},
    )
    assert s is not None
    assert s.price == 100.5


def test_parse_ticker_returns_none_when_no_price_at_all() -> None:
    assert parse_coinbase_ticker({"type": "ticker"}) is None


def test_parse_ticker_uses_mid_over_price_when_both_present() -> None:
    """If best_bid/best_ask present, mid takes precedence over the trade `price`."""
    s = parse_coinbase_ticker(
        {
            "type": "ticker",
            "best_bid": "99.0", "best_ask": "101.0",
            "price": "200.0",  # outlier we should ignore
        },
    )
    assert s is not None
    assert s.price == 100.0


def test_parse_ticker_handles_garbage_bid_falls_back_to_price() -> None:
    """If bid/ask present but unparseable, fall back to the `price` field."""
    s = parse_coinbase_ticker(
        {
            "type": "ticker",
            "best_bid": "x", "best_ask": "y",
            "price": "55.5",
        },
    )
    assert s is not None
    assert s.price == 55.5


def test_parse_ticker_non_positive_price_returns_none() -> None:
    assert parse_coinbase_ticker(
        {"type": "ticker", "price": "0.0"},
    ) is None


def test_parse_ticker_non_dict_returns_none() -> None:
    assert parse_coinbase_ticker("not a dict") is None
    assert parse_coinbase_ticker([1, 2, 3]) is None


# -------------------- construction --------------------

def test_constructor_rejects_zero_staleness() -> None:
    with pytest.raises(ValueError, match="max_staleness_seconds"):
        CoinbaseTickerStream(max_staleness_seconds=0.0)


def test_constructor_rejects_zero_capacity() -> None:
    with pytest.raises(ValueError, match="capacity"):
        CoinbaseTickerStream(capacity=0)


def test_default_ws_url_is_exchange_feed() -> None:
    stream = CoinbaseTickerStream()
    assert "ws-feed.exchange.coinbase.com" in stream._url


def test_name_default_and_custom() -> None:
    assert CoinbaseTickerStream().name == "coinbase"
    assert CoinbaseTickerStream(source_name="coinbase-mirror").name == "coinbase-mirror"


# -------------------- pre-run state --------------------

def test_initially_disconnected_with_no_samples() -> None:
    stream = CoinbaseTickerStream()
    assert stream.health == SourceHealth.DISCONNECTED
    assert stream.latest() is None


# -------------------- run() with FakePricingWS --------------------

async def test_run_sends_subscribe_message_with_correct_shape() -> None:
    """On connect, send the documented Coinbase subscribe payload."""
    captured_ws: list[FakePricingWS] = []

    def capturing_factory(_url, *a, **kw):
        ws = FakePricingWS(messages=[])
        captured_ws.append(ws)
        return ws

    stream = CoinbaseTickerStream(
        product_id="BTC-USD", ws_connect=capturing_factory,
    )
    await stream.run()
    assert len(captured_ws) == 1
    assert len(captured_ws[0].sent) == 1
    sub = json.loads(captured_ws[0].sent[0])
    assert sub == {
        "type": "subscribe",
        "product_ids": ["BTC-USD"],
        "channels": ["ticker"],
    }


async def test_run_skips_subscribe_ack_then_processes_ticker() -> None:
    msgs = [
        {"type": "subscriptions", "channels": [{"name": "ticker"}]},
        {"type": "ticker", "best_bid": "100.0", "best_ask": "101.0"},
        {"type": "heartbeat", "sequence": 1},
        {"type": "ticker", "best_bid": "200.0", "best_ask": "201.0"},
    ]
    stream = CoinbaseTickerStream(ws_connect=factory(messages=msgs))
    await stream.run()
    assert len(stream.recent(0)) == 2
    assert stream.latest().price == 200.5


async def test_run_keeps_only_capacity_samples() -> None:
    msgs = [
        {"type": "ticker", "best_bid": str(p), "best_ask": str(p + 1)}
        for p in range(1, 11)
    ]
    stream = CoinbaseTickerStream(
        capacity=4, ws_connect=factory(messages=msgs),
    )
    await stream.run()
    assert len(stream.recent(0)) == 4


async def test_disconnected_after_run_completes() -> None:
    stream = CoinbaseTickerStream(
        ws_connect=factory(messages=[
            {"type": "ticker", "best_bid": "1.0", "best_ask": "2.0"},
        ]),
    )
    await stream.run()
    assert stream.health == SourceHealth.DISCONNECTED


async def test_run_skips_non_json_frames() -> None:
    msgs: list = ["literally not json {oops"]
    stream = CoinbaseTickerStream(ws_connect=factory(messages=msgs))
    await stream.run()
    assert stream.latest() is None


# -------------------- health --------------------

async def test_health_ok_within_staleness_window() -> None:
    clock_v = [1000.0]
    def clock() -> float:
        return clock_v[0]
    stream = CoinbaseTickerStream(max_staleness_seconds=3.0, clock=clock)
    stream._connected = True
    stream._last_sample_at = 1000.0
    clock_v[0] = 1002.0
    assert stream.health == SourceHealth.OK


async def test_health_stale_when_aged_out() -> None:
    clock_v = [1000.0]
    def clock() -> float:
        return clock_v[0]
    stream = CoinbaseTickerStream(max_staleness_seconds=1.0, clock=clock)
    stream._connected = True
    stream._last_sample_at = 1000.0
    clock_v[0] = 1010.0
    assert stream.health == SourceHealth.STALE


# -------------------- start/aclose lifecycle --------------------

async def test_start_returns_task() -> None:
    stream = CoinbaseTickerStream(ws_connect=factory(messages=[]))
    task = await stream.start()
    assert isinstance(task, asyncio.Task)
    await stream.aclose()


async def test_start_twice_raises() -> None:
    stream = CoinbaseTickerStream(
        ws_connect=factory(messages=[], keep_open_seconds=10.0),
    )
    await stream.start()
    with pytest.raises(RuntimeError, match="already running"):
        await stream.start()
    await stream.aclose()


async def test_aclose_cancels_running_task() -> None:
    stream = CoinbaseTickerStream(
        ws_connect=factory(messages=[], keep_open_seconds=10.0),
    )
    await stream.start()
    assert stream.is_running
    await stream.aclose()
    assert not stream.is_running


async def test_aclose_idempotent_when_never_started() -> None:
    stream = CoinbaseTickerStream()
    await stream.aclose()
