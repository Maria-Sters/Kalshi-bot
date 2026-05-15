from __future__ import annotations

import re
import ssl
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from phantom.auth import KalshiSigner
from phantom.logging import get_logger

log = get_logger(__name__)

Side = Literal["yes", "no"]
Action = Literal["buy", "sell"]


# Redact any header echoed in error bodies. Two shapes covered:
#   - JSON:   "KALSHI-ACCESS-KEY": "value"
#   - HTTP:   KALSHI-ACCESS-KEY: value\n   (with various separators)
_REDACT_JSON_RE = re.compile(
    r'("KALSHI-ACCESS-(?:KEY|SIGNATURE|TIMESTAMP)"\s*:\s*)"[^"]*"',
    re.IGNORECASE,
)
_REDACT_HTTP_RE = re.compile(
    r'(KALSHI-ACCESS-(?:KEY|SIGNATURE|TIMESTAMP))\s*[:=]\s*([^\s,;"\']+)',
    re.IGNORECASE,
)


def _scrub_sensitive(text: str) -> str:
    """Replace any echoed KALSHI-ACCESS-* header values with <redacted>.

    Defense in depth: if Kalshi ever echoes request headers in an error body
    (some APIs do), the signature and timestamp must not land in logs.
    """
    text = _REDACT_JSON_RE.sub(r'\1"<redacted>"', text)
    text = _REDACT_HTTP_RE.sub(r"\1=<redacted>", text)
    return text


@dataclass(frozen=True)
class Balance:
    balance_cents: int
    payout_cents: int

    @property
    def balance_usd(self) -> float:
        return self.balance_cents / 100.0


@dataclass(frozen=True)
class PlacedOrder:
    order_id: str
    client_order_id: str
    status: str
    raw: dict[str, Any]


class KalshiAPIError(Exception):
    def __init__(self, status_code: int, body: str) -> None:
        sanitized = _scrub_sensitive(body)
        super().__init__(f"Kalshi API {status_code}: {sanitized[:500]}")
        self.status_code = status_code
        self.body = sanitized


# Conservative connection limits — Kalshi token-bucket basic tier is
# 200 read / 100 write tokens/sec; per-conn keepalive of 10 is plenty for
# the orchestrator's REST traffic. WS pool is a separate concern.
_DEFAULT_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)


class KalshiREST:
    """Minimal Kalshi REST client for Phase 0.

    Phase 0 scope: get_balance, place_order, cancel_order. The full client
    grows in Sprint 1+.
    """

    def __init__(
        self,
        base_url: str,
        signer: KalshiSigner,
        timeout_s: float = 10.0,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        limits: httpx.Limits | None = None,
        ca_bundle: ssl.SSLContext | str | Path | None = None,
    ) -> None:
        base = httpx.URL(base_url)
        if not base.scheme.startswith("https"):
            raise ValueError(f"base_url must be https, got {base.scheme!r}")
        self._base = base
        self._path_prefix = base.path.rstrip("/")
        self._signer = signer
        # Sprint 4 Day 9 (H3) — TLS cert pinning via CA-bundle restriction.
        # If `ca_bundle` is set, the inner httpx client uses an SSLContext
        # whose trust chain is restricted to the supplied bundle (rather
        # than the OS / certifi trust store). A MITM with a cert signed
        # by any other CA fails the handshake.
        #
        # Accepted forms:
        #   - None (default): no pinning; httpx uses the OS trust store.
        #   - str | Path: path to a PEM bundle; loaded via
        #     ssl.create_default_context(cafile=...). Operator populates
        #     it via `openssl s_client -connect api.elections.kalshi.com:443
        #     -showcerts` → concatenate the chain into a PEM → set
        #     `PHANTOM_KALSHI_TLS_CA_BUNDLE=<path>` in `.env`.
        #   - ssl.SSLContext: a fully-constructed context, used as-is.
        #     Useful for tests and for advanced cases (cipher restriction,
        #     SPKI hash verification via a load_verify_locations callback,
        #     etc.).
        verify_arg: ssl.SSLContext | bool
        if ca_bundle is None:
            verify_arg = True
        elif isinstance(ca_bundle, ssl.SSLContext):
            verify_arg = ca_bundle
        else:
            verify_arg = ssl.create_default_context(cafile=str(ca_bundle))
        # Stash the client kwargs so _reconnect_client can recreate
        # the inner httpx.AsyncClient with the same config (notably the
        # transport, which tests reuse across reconnects).
        self._client_kwargs: dict[str, Any] = {
            "http2": True,
            "timeout": timeout_s,
            "headers": {"Accept": "application/json", "User-Agent": "phantom-copy/0.0.1"},
            "verify": verify_arg,
            "transport": transport,
            "limits": limits or _DEFAULT_LIMITS,
        }
        self._client = httpx.AsyncClient(**self._client_kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> KalshiREST:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _url(self, suffix: str) -> tuple[httpx.URL, str]:
        path = self._path_prefix + suffix
        return self._base.copy_with(raw_path=path.encode("ascii")), path

    async def _reconnect_client(self) -> None:
        """Close + recreate the underlying httpx.AsyncClient.

        Kalshi's HTTP/2 server sends a graceful GoAway frame at
        last_stream_id ~39,999 (~20K client-initiated requests) on a
        single long-lived connection. After that, the next request
        raises RemoteProtocolError. Reconnecting lets long-running
        scripts (backfills) keep going past the limit.
        """
        await self._client.aclose()
        self._client = httpx.AsyncClient(**self._client_kwargs)

    async def _do_request(
        self,
        method: str,
        suffix: str,
        *,
        json: dict[str, Any] | None,
        params: dict[str, Any] | None,
    ) -> tuple[httpx.Response, str]:
        """Sign and dispatch one HTTP request. Returns (response, signed_path).

        Raises httpx errors directly — the caller decides retry semantics.
        Re-signs on each call so a retry after reconnect uses a fresh
        timestamp (Kalshi rejects signatures older than ~5s).
        """
        url, signed_path = self._url(suffix)
        signed = self._signer.sign(method, signed_path)
        headers = signed.as_dict()
        if json is not None:
            headers["Content-Type"] = "application/json"
        resp = await self._client.request(
            method, url, headers=headers, params=params, json=json
        )
        return resp, signed_path

    async def _request(
        self,
        method: str,
        suffix: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            resp, signed_path = await self._do_request(
                method, suffix, json=json, params=params,
            )
        except httpx.RemoteProtocolError as exc:
            log.warning(
                "rest_protocol_error_reconnect",
                method=method, path=suffix, error=str(exc),
            )
            await self._reconnect_client()
            try:
                resp, signed_path = await self._do_request(
                    method, suffix, json=json, params=params,
                )
            except httpx.HTTPError as exc2:
                log.error(
                    "rest_transport_error",
                    method=method, path=suffix,
                    error=str(exc2), error_type=type(exc2).__name__,
                )
                raise
        except httpx.HTTPError as exc:
            log.error(
                "rest_transport_error",
                method=method, path=suffix,
                error=str(exc), error_type=type(exc).__name__,
            )
            raise
        if resp.status_code >= 400:
            sanitized = _scrub_sensitive(resp.text)
            log.warning(
                "rest_error_response",
                method=method, path=signed_path,
                status=resp.status_code, body=sanitized[:500],
            )
            raise KalshiAPIError(resp.status_code, resp.text)
        log.debug("rest_ok", method=method, path=signed_path, status=resp.status_code)
        if not resp.content:
            return {}
        return resp.json()

    async def get_balance(self) -> Balance:
        data = await self._request("GET", "/portfolio/balance")
        return Balance(
            balance_cents=int(data.get("balance", 0)),
            payout_cents=int(data.get("payout", 0)),
        )

    async def place_order(
        self,
        ticker: str,
        side: Side,
        action: Action,
        count: int,
        price_cents: int,
        *,
        client_order_id: str | None = None,
    ) -> PlacedOrder:
        if not 1 <= price_cents <= 99:
            raise ValueError(f"price_cents must be in 1..99, got {price_cents}")
        if count <= 0:
            raise ValueError(f"count must be positive, got {count}")
        cid = client_order_id or str(uuid.uuid4())
        body: dict[str, Any] = {
            "ticker": ticker,
            "client_order_id": cid,
            "side": side,
            "action": action,
            "type": "limit",
            "count": count,
        }
        if side == "yes":
            body["yes_price"] = price_cents
        else:
            body["no_price"] = price_cents
        data = await self._request("POST", "/portfolio/orders", json=body)
        order = data.get("order") if isinstance(data, dict) else None
        if not isinstance(order, dict):
            order = data if isinstance(data, dict) else {}
        order_id = str(order.get("order_id") or "")
        if not order_id:
            raise KalshiAPIError(
                200, f"place_order 2xx returned no order_id; raw={data!r}"
            )
        return PlacedOrder(
            order_id=order_id,
            client_order_id=cid,
            status=str(order.get("status", "")),
            raw=order,
        )

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        if not order_id:
            raise ValueError("order_id must be non-empty")
        return await self._request("DELETE", f"/portfolio/orders/{order_id}")
