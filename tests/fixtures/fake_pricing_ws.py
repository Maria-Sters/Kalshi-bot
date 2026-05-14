"""Fake WebSocket for testing Binance/Coinbase ticker streams.

Implements just enough of the websockets.connect()-returned object that
our streams use: async context manager, async-iterable, `send`.

Construct with a list of payloads (dicts or JSON strings). The fixture
yields them when iterated; `send` calls are captured for assertions.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any


class FakePricingWS:
    """Scripted WS double for external-price-source tests."""

    def __init__(
        self,
        messages: list[Any] | None = None,
        *,
        per_message_delay: float = 0.0,
        keep_open_seconds: float = 0.0,
    ) -> None:
        self._messages: list[str] = []
        for m in messages or []:
            self._messages.append(m if isinstance(m, str) else json.dumps(m))
        self._per_message_delay = per_message_delay
        self._keep_open_seconds = keep_open_seconds
        self.sent: list[str] = []
        self.entered = False
        self.closed = False

    async def __aenter__(self) -> FakePricingWS:
        self.entered = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.closed = True

    async def send(self, msg: str) -> None:
        self.sent.append(msg)

    def __aiter__(self) -> AsyncIterator[str]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[str]:
        for m in self._messages:
            if self._per_message_delay:
                await asyncio.sleep(self._per_message_delay)
            yield m
        if self._keep_open_seconds:
            await asyncio.sleep(self._keep_open_seconds)


def factory(messages: list[Any] | None = None, **kwargs: Any):
    """Return a ws_connect-compatible callable. Each call yields a fresh FakePricingWS.

    Usage in tests:
        stream = BinanceTickerStream(ws_connect=factory(messages=[msg1, msg2]))
        await stream.run()
    """
    def _connect(_url: str, *_args: Any, **_kwargs: Any) -> FakePricingWS:
        return FakePricingWS(messages, **kwargs)
    return _connect
