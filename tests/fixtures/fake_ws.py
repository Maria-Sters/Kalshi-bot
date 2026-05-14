"""Stateful FakeWS for pool tests.

Implements the `WSLike` protocol from `phantom.kalshi.pool.conn` without
inheriting from KalshiWS. Each instance scripts a list of payloads to emit
in order, with optional per-frame delays, and supports simulating mid-loop
disconnects.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any


class FakeWSClosed(Exception):
    """Raised inside messages() to simulate a server-initiated close."""


class FakeWS:
    """A scripted WebSocket double.

    Args:
        frames: list of dict payloads to emit in order.
        delays: optional list (same length as frames) of per-frame delays in
            seconds before the next frame is yielded. None = emit immediately.
        close_after_frame: if set, raise FakeWSClosed after yielding that
            index (0-based) — simulates server hangup.
    """

    def __init__(
        self,
        frames: list[dict[str, Any]] | None = None,
        *,
        delays: list[float] | None = None,
        close_after_frame: int | None = None,
    ) -> None:
        self._frames = list(frames or [])
        self._delays = list(delays or [])
        self._close_after = close_after_frame
        self.subscribed_channels: list[tuple[str, tuple[str, ...]]] = []
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> FakeWS:
        self.entered = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.exited = True

    async def subscribe(self, channel: str, market_tickers: list[str]) -> int:
        self.subscribed_channels.append((channel, tuple(market_tickers)))
        return len(self.subscribed_channels)

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        for i, payload in enumerate(self._frames):
            if self._delays and i < len(self._delays):
                await asyncio.sleep(self._delays[i])
            yield payload
            if self._close_after is not None and i == self._close_after:
                raise FakeWSClosed("scripted disconnect")


def factory(*args: Any, **kwargs: Any):
    """Return a FakeWS factory (Callable[[], AsyncContextManager[FakeWS]]).

    Each invocation of the returned factory creates a NEW FakeWS — this
    matches the production pattern where `lambda: KalshiWS(url, signer)`
    creates a fresh connection each call.
    """
    def _make() -> FakeWS:
        return FakeWS(*args, **kwargs)
    return _make
