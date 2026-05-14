"""Binance public bookTicker WebSocket source.

Connects to `wss://stream.binance.com:9443/ws/{symbol}@bookTicker`.
Public stream — no auth required. Updates whenever the best bid or ask
changes (typically many times per second on BTCUSDT).

Implements the `ExternalPriceSource` Protocol from `phantom.signals`.
The runner instantiates this, drives `run()` as a task, and reads
`latest()` / `recent()` / `health` when assembling each `MarketView`.

Message shape (Binance bookTicker):
    {
        "u": 12345,        # order book update id
        "s": "BTCUSDT",
        "b": "90123.44",   # best bid price
        "B": "1.234",      # best bid qty
        "a": "90123.46",   # best ask price
        "A": "5.678"       # best ask qty
    }
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import websockets

from phantom.logging import get_logger
from phantom.signals.external import ExternalSample, SourceHealth

log = get_logger(__name__)


def parse_binance_bookticker(
    payload: Any,
    *,
    clock: Callable[[], float] = time.time,
    source_name: str = "binance",
) -> ExternalSample | None:
    """Parse one bookTicker message into an `ExternalSample`.

    Returns None on any of: not a dict, missing fields, non-numeric
    price strings, non-positive prices.

    The price recorded is the bid/ask midpoint. Binance ships strings
    like `"90123.44"` rather than numbers — they encode precise decimal
    safely. We parse to float for the midpoint; precision is fine for
    a feed reference price.
    """
    if not isinstance(payload, dict):
        return None
    bid_raw = payload.get("b")
    ask_raw = payload.get("a")
    if bid_raw is None or ask_raw is None:
        return None
    try:
        bid = float(bid_raw)
        ask = float(ask_raw)
    except (TypeError, ValueError):
        return None
    if bid <= 0 or ask <= 0:
        return None
    return ExternalSample(price=(bid + ask) / 2.0, ts=clock(), source_name=source_name)


# Type alias for the websocket-connect factory we inject for tests.
WSConnectFactory = Callable[..., Any]


class BinanceTickerStream:
    """Binance public bookTicker WS subscriber. Implements ExternalPriceSource.

    Lifecycle:
        stream = BinanceTickerStream()
        task = asyncio.create_task(stream.run())   # runs forever
        # ... query stream.latest() / stream.health from another coroutine ...
        await stream.aclose()                      # cancel + cleanup

    Health rules:
        OK            — WS connected AND a sample arrived within `max_staleness_seconds`.
        STALE         — WS connected but no sample within `max_staleness_seconds`.
        DISCONNECTED  — WS connect loop not running OR the WS session ended.
    """

    DEFAULT_WS_BASE = "wss://stream.binance.com:9443/ws"

    def __init__(
        self,
        *,
        symbol: str = "btcusdt",
        ws_url: str | None = None,
        max_staleness_seconds: float = 5.0,
        capacity: int = 1024,
        clock: Callable[[], float] = time.time,
        ws_connect: WSConnectFactory | None = None,
        source_name: str = "binance",
    ) -> None:
        if max_staleness_seconds <= 0:
            raise ValueError(f"max_staleness_seconds must be >0, got {max_staleness_seconds}")
        if capacity < 1:
            raise ValueError(f"capacity must be >=1, got {capacity}")
        self._symbol = symbol.lower()
        self._url = ws_url or f"{self.DEFAULT_WS_BASE}/{self._symbol}@bookTicker"
        self._max_staleness = max_staleness_seconds
        self._samples: deque[ExternalSample] = deque(maxlen=capacity)
        self._last_sample_at: float | None = None
        self._connected = False
        self._clock = clock
        self._ws_connect = ws_connect or websockets.connect
        self._source_name = source_name
        self._task: asyncio.Task[None] | None = None

    @property
    def name(self) -> str:
        return self._source_name

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def latest(self) -> ExternalSample | None:
        if not self._samples:
            return None
        return self._samples[-1]

    def recent(self, since_ms: int) -> tuple[ExternalSample, ...]:
        cutoff = since_ms / 1000.0
        return tuple(s for s in self._samples if s.ts >= cutoff)

    @property
    def health(self) -> SourceHealth:
        if not self._connected:
            return SourceHealth.DISCONNECTED
        if self._last_sample_at is None:
            return SourceHealth.STALE
        if (self._clock() - self._last_sample_at) > self._max_staleness:
            return SourceHealth.STALE
        return SourceHealth.OK

    async def run(self) -> None:
        """Run the WS subscription loop. Cancel from outside to stop."""
        try:
            async with self._ws_connect(self._url) as ws:
                self._connected = True
                log.info("binance_ws_connected", url=self._url)
                async for raw in ws:
                    text = raw.decode() if isinstance(raw, bytes) else raw
                    try:
                        payload = json.loads(text)
                    except json.JSONDecodeError:
                        log.warning("binance_ws_non_json", preview=text[:200])
                        continue
                    sample = parse_binance_bookticker(
                        payload, clock=self._clock, source_name=self._source_name,
                    )
                    if sample is None:
                        continue
                    self._samples.append(sample)
                    self._last_sample_at = sample.ts
        finally:
            self._connected = False
            log.info("binance_ws_disconnected", url=self._url)

    async def start(self) -> asyncio.Task[None]:
        """Convenience: launch `run()` as an asyncio.Task and return it."""
        if self._task is not None and not self._task.done():
            raise RuntimeError("BinanceTickerStream already running")
        self._task = asyncio.create_task(self.run(), name=f"binance-{self._symbol}")
        return self._task

    async def aclose(self) -> None:
        """Cancel the running task and wait for clean unwind. Idempotent."""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass
        self._task = None
