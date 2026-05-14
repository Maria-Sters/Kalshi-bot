"""Coinbase Exchange public ticker WebSocket source.

Connects to `wss://ws-feed.exchange.coinbase.com`. Public feed — no auth
required. Must explicitly subscribe after connect.

Implements the `ExternalPriceSource` Protocol from `phantom.signals`.

Subscribe message:
    {
        "type": "subscribe",
        "product_ids": ["BTC-USD"],
        "channels": ["ticker"]
    }

Incoming ticker message:
    {
        "type": "ticker",
        "sequence": 12345,
        "product_id": "BTC-USD",
        "price": "90123.45",
        "best_bid": "90123.44",
        "best_ask": "90123.46",
        "time": "2026-05-21T17:00:00.123Z",
        ...
    }

We compute mid from best_bid/best_ask just like Binance. Coinbase also
sends `subscriptions` ack messages on connect — these get filtered out
by the parser since they lack price fields.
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


def parse_coinbase_ticker(
    payload: Any,
    *,
    clock: Callable[[], float] = time.time,
    source_name: str = "coinbase",
) -> ExternalSample | None:
    """Parse one ticker channel message into an `ExternalSample`.

    Returns None on subscribe-ack messages, heartbeats, or any malformed
    payload. Like Binance, we use the bid/ask midpoint as the canonical
    price; falls back to `price` if best_bid/best_ask are absent.
    """
    if not isinstance(payload, dict):
        return None
    msg_type = payload.get("type")
    if msg_type != "ticker":
        return None
    bid_raw = payload.get("best_bid")
    ask_raw = payload.get("best_ask")
    price: float | None = None
    if bid_raw is not None and ask_raw is not None:
        try:
            bid = float(bid_raw)
            ask = float(ask_raw)
        except (TypeError, ValueError):
            bid = ask = 0.0
        if bid > 0 and ask > 0:
            price = (bid + ask) / 2.0
    if price is None:
        # Fallback: use `price` field if bid/ask unparseable.
        raw_price = payload.get("price")
        if raw_price is None:
            return None
        try:
            p = float(raw_price)
        except (TypeError, ValueError):
            return None
        if p <= 0:
            return None
        price = p
    return ExternalSample(price=price, ts=clock(), source_name=source_name)


WSConnectFactory = Callable[..., Any]


class CoinbaseTickerStream:
    """Coinbase Exchange ticker WS subscriber. Implements ExternalPriceSource.

    Unlike Binance, Coinbase requires an explicit subscribe message sent
    after connect. We send it once on `run()` entry.
    """

    DEFAULT_WS_URL = "wss://ws-feed.exchange.coinbase.com"

    def __init__(
        self,
        *,
        product_id: str = "BTC-USD",
        ws_url: str | None = None,
        max_staleness_seconds: float = 5.0,
        capacity: int = 1024,
        clock: Callable[[], float] = time.time,
        ws_connect: WSConnectFactory | None = None,
        source_name: str = "coinbase",
    ) -> None:
        if max_staleness_seconds <= 0:
            raise ValueError(f"max_staleness_seconds must be >0, got {max_staleness_seconds}")
        if capacity < 1:
            raise ValueError(f"capacity must be >=1, got {capacity}")
        self._product_id = product_id
        self._url = ws_url or self.DEFAULT_WS_URL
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
        """Connect, subscribe, loop reading ticker messages. Cancel to stop."""
        subscribe_msg = json.dumps({
            "type": "subscribe",
            "product_ids": [self._product_id],
            "channels": ["ticker"],
        })
        try:
            async with self._ws_connect(self._url) as ws:
                await ws.send(subscribe_msg)
                self._connected = True
                log.info(
                    "coinbase_ws_connected",
                    url=self._url, product_id=self._product_id,
                )
                async for raw in ws:
                    text = raw.decode() if isinstance(raw, bytes) else raw
                    try:
                        payload = json.loads(text)
                    except json.JSONDecodeError:
                        log.warning("coinbase_ws_non_json", preview=text[:200])
                        continue
                    sample = parse_coinbase_ticker(
                        payload, clock=self._clock, source_name=self._source_name,
                    )
                    if sample is None:
                        continue
                    self._samples.append(sample)
                    self._last_sample_at = sample.ts
        finally:
            self._connected = False
            log.info("coinbase_ws_disconnected", url=self._url)

    async def start(self) -> asyncio.Task[None]:
        if self._task is not None and not self._task.done():
            raise RuntimeError("CoinbaseTickerStream already running")
        self._task = asyncio.create_task(self.run(), name=f"coinbase-{self._product_id}")
        return self._task

    async def aclose(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass
        self._task = None
