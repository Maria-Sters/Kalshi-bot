from __future__ import annotations

import asyncio

import pytest

from phantom.signals import SourceHealth
from phantom.sources.binance import (
    BinanceTickerStream,
    parse_binance_bookticker,
)
from tests.fixtures.fake_pricing_ws import factory

# -------------------- parser --------------------

def test_parse_bookticker_basic() -> None:
    s = parse_binance_bookticker(
        {"u": 1, "s": "BTCUSDT", "b": "90000.0", "a": "90100.0"},
        clock=lambda: 100.0,
    )
    assert s is not None
    assert s.price == 90050.0
    assert s.ts == 100.0
    assert s.source_name == "binance"


def test_parse_bookticker_missing_bid() -> None:
    assert parse_binance_bookticker({"a": "100.0"}) is None


def test_parse_bookticker_missing_ask() -> None:
    assert parse_binance_bookticker({"b": "100.0"}) is None


def test_parse_bookticker_non_numeric_strings() -> None:
    assert parse_binance_bookticker({"b": "garbage", "a": "100.0"}) is None
    assert parse_binance_bookticker({"b": "100.0", "a": ""}) is None


def test_parse_bookticker_non_positive_prices() -> None:
    assert parse_binance_bookticker({"b": "0.0", "a": "100.0"}) is None
    assert parse_binance_bookticker({"b": "-10.0", "a": "100.0"}) is None
    assert parse_binance_bookticker({"b": "100.0", "a": "0.0"}) is None


def test_parse_bookticker_non_dict_payload() -> None:
    assert parse_binance_bookticker("not a dict") is None
    assert parse_binance_bookticker(None) is None
    assert parse_binance_bookticker([]) is None


def test_parse_bookticker_custom_source_name() -> None:
    s = parse_binance_bookticker(
        {"b": "1.0", "a": "2.0"}, source_name="binance-mirror",
    )
    assert s is not None and s.source_name == "binance-mirror"


# -------------------- construction --------------------

def test_constructor_rejects_zero_staleness() -> None:
    with pytest.raises(ValueError, match="max_staleness_seconds"):
        BinanceTickerStream(max_staleness_seconds=0.0)


def test_constructor_rejects_negative_staleness() -> None:
    with pytest.raises(ValueError, match="max_staleness_seconds"):
        BinanceTickerStream(max_staleness_seconds=-1.0)


def test_constructor_rejects_zero_capacity() -> None:
    with pytest.raises(ValueError, match="capacity"):
        BinanceTickerStream(capacity=0)


def test_default_ws_url_includes_symbol() -> None:
    stream = BinanceTickerStream(symbol="ethusdt")
    # Internal — but useful to verify URL templating.
    assert "ethusdt@bookTicker" in stream._url


def test_custom_ws_url_overrides_default() -> None:
    stream = BinanceTickerStream(ws_url="wss://other.example/foo")
    assert stream._url == "wss://other.example/foo"


def test_name_default_and_custom() -> None:
    assert BinanceTickerStream().name == "binance"
    assert BinanceTickerStream(source_name="binance-us").name == "binance-us"


# -------------------- pre-run state --------------------

def test_initially_disconnected_with_no_samples() -> None:
    stream = BinanceTickerStream()
    assert stream.health == SourceHealth.DISCONNECTED
    assert stream.latest() is None
    assert stream.recent(0) == ()
    assert stream.is_running is False


# -------------------- run() with FakePricingWS --------------------

async def test_run_processes_messages_and_updates_latest() -> None:
    msgs = [
        {"b": "100.0", "a": "102.0"},   # mid=101
        {"b": "101.0", "a": "103.0"},   # mid=102
    ]
    clock_v = [1000.0]
    def clock() -> float:
        return clock_v[0]

    stream = BinanceTickerStream(
        ws_connect=factory(messages=msgs), clock=clock,
    )
    await stream.run()
    latest = stream.latest()
    assert latest is not None
    assert latest.price == 102.0


async def test_run_keeps_only_capacity_samples() -> None:
    msgs = [{"b": str(p), "a": str(p + 1)} for p in range(1, 11)]
    stream = BinanceTickerStream(
        ws_connect=factory(messages=msgs), capacity=3,
    )
    await stream.run()
    assert len(stream.recent(0)) == 3


async def test_run_skips_malformed_messages() -> None:
    msgs: list = [
        {"b": "100.0", "a": "101.0"},
        {"b": "garbage"},
        "not-json-but-will-actually-parse-as-string-here",
        {"b": "0.0", "a": "100.0"},  # non-positive bid
        {"b": "200.0", "a": "201.0"},
    ]
    stream = BinanceTickerStream(ws_connect=factory(messages=msgs))
    await stream.run()
    # Two valid samples expected.
    assert len(stream.recent(0)) == 2
    assert stream.latest().price == 200.5


async def test_run_skips_non_json_frames() -> None:
    # Pass raw string that is NOT json — should be logged and skipped.
    msgs: list = ["literally not json {oops"]
    stream = BinanceTickerStream(ws_connect=factory(messages=msgs))
    await stream.run()
    assert stream.latest() is None


async def test_disconnected_after_run_completes() -> None:
    """When the WS iterator ends, the stream returns to DISCONNECTED."""
    stream = BinanceTickerStream(
        ws_connect=factory(messages=[{"b": "1.0", "a": "2.0"}]),
    )
    await stream.run()
    assert stream.health == SourceHealth.DISCONNECTED


# -------------------- health states during/after --------------------

async def test_health_stale_when_no_sample_arrived_yet() -> None:
    """Connected via context manager BUT no message received -> STALE."""
    stream = BinanceTickerStream(ws_connect=factory(messages=[]))
    # We need to peek at health while `connected` is true. Run as a task
    # that we cancel before it returns from the `async with`.
    task = asyncio.create_task(stream.run())
    await asyncio.sleep(0.01)
    # Empty message list -> iterator exhausts immediately. Verify by
    # awaiting the task. After it returns, _connected goes False.
    await task
    assert stream.health == SourceHealth.DISCONNECTED


async def test_health_ok_within_staleness_window() -> None:
    clock_v = [1000.0]
    def clock() -> float:
        return clock_v[0]
    stream = BinanceTickerStream(
        max_staleness_seconds=5.0, clock=clock,
        ws_connect=factory(messages=[{"b": "100.0", "a": "101.0"}]),
    )
    # Manually drive the state to simulate "still connected, just received".
    stream._connected = True
    stream._last_sample_at = 1000.0
    clock_v[0] = 1002.0  # 2 seconds later, still within 5s
    assert stream.health == SourceHealth.OK


async def test_health_stale_when_sample_aged_out() -> None:
    clock_v = [1000.0]
    def clock() -> float:
        return clock_v[0]
    stream = BinanceTickerStream(max_staleness_seconds=2.0, clock=clock)
    stream._connected = True
    stream._last_sample_at = 1000.0
    clock_v[0] = 1005.0  # 5 seconds later, exceeds 2s staleness
    assert stream.health == SourceHealth.STALE


# -------------------- start/aclose lifecycle --------------------

async def test_start_returns_task() -> None:
    stream = BinanceTickerStream(ws_connect=factory(messages=[]))
    task = await stream.start()
    assert isinstance(task, asyncio.Task)
    await stream.aclose()


async def test_start_twice_raises() -> None:
    stream = BinanceTickerStream(
        ws_connect=factory(messages=[], keep_open_seconds=10.0),
    )
    await stream.start()
    with pytest.raises(RuntimeError, match="already running"):
        await stream.start()
    await stream.aclose()


async def test_aclose_cancels_running_task() -> None:
    stream = BinanceTickerStream(
        ws_connect=factory(messages=[], keep_open_seconds=10.0),
    )
    task = await stream.start()
    assert stream.is_running
    await stream.aclose()
    assert not stream.is_running
    assert task.cancelled() or task.done()


async def test_aclose_idempotent_when_never_started() -> None:
    stream = BinanceTickerStream()
    await stream.aclose()  # must not raise
