from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from phantom.auth import KalshiSigner
from phantom.logging import get_logger

log = get_logger(__name__)


class KalshiWS:
    """Minimal Kalshi WebSocket client for Phase 0.

    Subscribes to one channel for a list of market tickers and yields
    incoming JSON messages. The full hardened 6-layer pool is Sprint 1.
    """

    def __init__(self, ws_url: str, signer: KalshiSigner) -> None:
        path = urlsplit(ws_url).path
        if not path:
            raise ValueError(f"ws_url has no path component: {ws_url!r}")
        self._url = ws_url
        self._path = path
        self._signer = signer
        self._conn: ClientConnection | None = None
        self._next_id = 1

    async def __aenter__(self) -> KalshiWS:
        signed = self._signer.sign("GET", self._path)
        log.debug("ws_connect_attempt", url=self._url, path=self._path)
        self._conn = await websockets.connect(
            self._url,
            additional_headers=signed.as_dict(),
            max_size=2**20,
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
            ssl=True,
        )
        log.info("ws_connected", url=self._url)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            log.info("ws_closed", url=self._url)

    async def subscribe(self, channel: str, market_tickers: list[str]) -> int:
        if self._conn is None:
            raise RuntimeError("WebSocket not connected; use 'async with'")
        msg_id = self._next_id
        self._next_id += 1
        payload = {
            "id": msg_id,
            "cmd": "subscribe",
            "params": {"channels": [channel], "market_tickers": market_tickers},
        }
        await self._conn.send(json.dumps(payload))
        log.debug(
            "ws_subscribed",
            channel=channel, ticker_count=len(market_tickers), sub_id=msg_id,
        )
        return msg_id

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        if self._conn is None:
            raise RuntimeError("WebSocket not connected; use 'async with'")
        try:
            async for raw in self._conn:
                text = raw.decode() if isinstance(raw, bytes) else raw
                try:
                    yield json.loads(text)
                except json.JSONDecodeError as exc:
                    log.error("ws_non_json_frame", preview=text[:200])
                    raise RuntimeError(f"WS sent non-JSON frame: {text[:200]!r}") from exc
        except ConnectionClosed as exc:
            log.warning("ws_closed_during_recv", code=exc.code, reason=str(exc.reason))
            raise RuntimeError(
                f"WS closed before reaching frame target: code={exc.code} reason={exc.reason!r}"
            ) from exc
