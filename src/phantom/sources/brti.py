"""CF Benchmarks BRTI WebSocket client.

Sprint 5 Day 7 (c) alpha-source foundation. Kalshi KXBTC15M / KXBTC
markets settle on a 60-second average of the CF Benchmarks Bitcoin
Real-Time Index (BRTI) before close. BRTI itself ticks once per
second and aggregates order data across multiple constituent
exchanges (Coinbase, Kraken, Bitstamp, LMAX Digital, itBit; explicitly
NOT Binance).

For an alpha-source strategy on Kalshi B-prefix bins, we want the
BRTI tick stream banked so we can:

  1. Use BRTI directly as the external reference (vs Binance/Coinbase
     consensus proxy) — closer to actual settlement.
  2. Cross-reference BRTI ticks against our orderbook captures to
     detect lead/lag during volatile minutes (the asymmetric-info
     thesis).
  3. Compute the actual 60s-average settlement value for any past
     market to ground-truth backtest results.

Access:

  CF Benchmarks' public web app displays the BRTI live via a public
  WebSocket. Auth credentials are embedded in the page HTML (the
  app is read-only for anonymous browsers). Probed empirically
  2026-05-18:

    URL:     wss://www.cfbenchmarks.com/ws/v4
    Auth:    HTTP Basic in WS upgrade headers
             ID = cfbenchmarksws2
             PW = e3709a02-9876-45ea-ac46-e9020e06d7c6

  The credentials are static and tied to the public-website read
  scope. They were verified working against `id=BRTI, stream=value`.

  Subscribe message (after WS upgrade with Basic Auth):
    {"type": "subscribe", "id": "BRTI", "stream": "value"}

  Server responds with one tick per second:
    {"type":"value", "time":<epoch_ms>, "id":"BRTI", "value":"<price_str>"}

  Pricing format: USD per BTC, string-encoded with 2 decimals.

Without auth credentials, the WS connects but rejects subscribes
("Unrecognised id"). With JSON-message auth attempts, the server
returns "Unrecognised cmd" — auth must be at the HTTP upgrade level.

Historical ticks: NOT freely available via this endpoint. The
public WS only streams live data. Historical access requires a
paid CF Benchmarks subscription. Workaround for backtest: use
Coinbase (a BRTI constituent) as proxy for past values; bank BRTI
ticks live going forward for the eventual ground-truth dataset.

Tests: tests/test_sources_brti.py covers _parse_tick and the
subscribe message construction. Live WS interaction is not
unit-tested (would require either a recorded fixture or a real
network call).
"""
from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import websockets
from websockets.exceptions import ConnectionClosed

from phantom.logging import get_logger

log = get_logger(__name__)


# Public credentials embedded in the CF Benchmarks BRTI page HTML.
# These are read-only and tied to the public visualization scope.
BRTI_WS_URL = "wss://www.cfbenchmarks.com/ws/v4"
BRTI_PUBLIC_API_KEY_ID = "cfbenchmarksws2"
BRTI_PUBLIC_API_KEY_PASSWORD = "e3709a02-9876-45ea-ac46-e9020e06d7c6"


@dataclass(frozen=True, slots=True)
class BRTITick:
    """One BRTI tick — point-in-time index value at 1-sec cadence."""
    time_ms: int       # epoch milliseconds when the index was computed
    value: float       # BTC-USD index value (e.g., 77206.55)
    received_at_ms: int  # wall-clock receive time on our side


def _parse_tick(payload: dict, received_at_ms: int) -> BRTITick | None:
    """Parse one server frame into a BRTITick.

    Server schema (verified 2026-05-18):
      {"type":"value", "time":<epoch_ms_int>, "id":"BRTI",
       "value":"<price_str>"}

    Other frame types (subscribe ACKs, errors, unknowns) yield None.
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("type") != "value":
        return None
    if payload.get("id") != "BRTI":
        return None
    raw_time = payload.get("time")
    raw_val = payload.get("value")
    try:
        time_ms = int(raw_time)
    except (TypeError, ValueError):
        return None
    try:
        value = float(raw_val)
    except (TypeError, ValueError):
        return None
    return BRTITick(
        time_ms=time_ms, value=value, received_at_ms=received_at_ms,
    )


def _basic_auth_header(key_id: str, password: str) -> dict[str, str]:
    """Build the HTTP Basic auth header used in the WS upgrade."""
    raw = f"{key_id}:{password}".encode()
    token = base64.b64encode(raw).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


class BRTIClient:
    """Async client for the CF Benchmarks BRTI WS stream.

    Usage:

        async with BRTIClient() as client:
            async for tick in client.subscribe():
                print(tick.time_ms, tick.value)

    Connects once per `__aenter__`; the iterator yields ticks until
    the WS closes or the caller breaks out. Reconnection is the
    caller's responsibility (mirrors KalshiWS — pool-level reconnect
    or simple `while True: async with ...` retry loop).
    """

    def __init__(
        self,
        *,
        url: str = BRTI_WS_URL,
        api_key_id: str = BRTI_PUBLIC_API_KEY_ID,
        api_key_password: str = BRTI_PUBLIC_API_KEY_PASSWORD,
        open_timeout: float = 10.0,
    ) -> None:
        self._url = url
        self._headers = _basic_auth_header(api_key_id, api_key_password)
        self._open_timeout = open_timeout
        self._ws: websockets.ClientConnection | None = None

    async def __aenter__(self) -> BRTIClient:
        log.debug("brti_connect_attempt", url=self._url)
        self._ws = await websockets.connect(
            self._url,
            additional_headers=self._headers,
            open_timeout=self._open_timeout,
            max_size=2**20,
            ping_interval=20,
            ping_timeout=20,
            ssl=True,
        )
        log.info("brti_connected", url=self._url)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
            log.info("brti_closed", url=self._url)

    async def subscribe(self) -> AsyncIterator[BRTITick]:
        """Subscribe to BRTI/value and yield BRTITick per server frame.

        Yields each parsed tick. Non-tick frames (subscribe ACK,
        errors, unknowns) are silently skipped — the consumer just
        sees the tick stream. On WS close (network drop, server
        disconnect), the iterator raises RuntimeError so callers
        can detect and reconnect.
        """
        if self._ws is None:
            raise RuntimeError(
                "BRTIClient not connected; use 'async with BRTIClient() as c'"
            )

        # Subscribe
        sub_msg = {"type": "subscribe", "id": "BRTI", "stream": "value"}
        await self._ws.send(json.dumps(sub_msg))
        log.debug("brti_subscribed", channel="value", ticker="BRTI")

        # Iterate frames
        try:
            async for raw in self._ws:
                received_at_ms = _now_ms()
                text = raw.decode() if isinstance(raw, bytes) else raw
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    log.warning("brti_non_json_frame", preview=text[:200])
                    continue
                tick = _parse_tick(payload, received_at_ms)
                if tick is not None:
                    yield tick
                elif isinstance(payload, dict):
                    # Subscribe ACK or error — useful for debugging
                    if payload.get("success") is False:
                        log.warning(
                            "brti_server_error",
                            type=payload.get("type"),
                            reason=payload.get("reason"),
                        )
                    else:
                        log.debug(
                            "brti_non_tick_frame",
                            type=payload.get("type"),
                        )
        except ConnectionClosed as exc:
            log.warning(
                "brti_ws_closed_during_recv",
                code=exc.code, reason=str(exc.reason),
            )
            raise RuntimeError(
                f"BRTI WS closed: code={exc.code} reason={exc.reason!r}"
            ) from exc


async def collect_ticks(
    duration_s: float,
    *,
    client_kwargs: dict | None = None,
) -> list[BRTITick]:
    """Convenience: connect, subscribe, collect ticks for N seconds.

    Useful for smoke tests and one-shot data pulls. Not intended for
    long-running capture (use a Parquet-backed recorder analogous to
    `scripts/capture_orderbook.py` for that).
    """
    kwargs = client_kwargs or {}
    out: list[BRTITick] = []
    async with BRTIClient(**kwargs) as client:
        try:
            async with asyncio.timeout(duration_s):
                async for tick in client.subscribe():
                    out.append(tick)
        except TimeoutError:
            pass
    return out
