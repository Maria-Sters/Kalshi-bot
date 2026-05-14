from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from phantom.auth import KalshiSigner

Side = Literal["yes", "no"]
Action = Literal["buy", "sell"]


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
        super().__init__(f"Kalshi API {status_code}: {body[:500]}")
        self.status_code = status_code
        self.body = body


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
    ) -> None:
        base = httpx.URL(base_url)
        if not base.scheme.startswith("https"):
            raise ValueError(f"base_url must be https, got {base.scheme!r}")
        self._base = base
        self._path_prefix = base.path.rstrip("/")
        self._signer = signer
        self._client = httpx.AsyncClient(
            http2=True,
            timeout=timeout_s,
            headers={"Accept": "application/json", "User-Agent": "phantom-copy/0.0.1"},
            verify=True,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> KalshiREST:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _url(self, suffix: str) -> tuple[httpx.URL, str]:
        path = self._path_prefix + suffix
        return self._base.copy_with(raw_path=path.encode("ascii")), path

    async def _request(
        self,
        method: str,
        suffix: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url, signed_path = self._url(suffix)
        signed = self._signer.sign(method, signed_path)
        headers = signed.as_dict()
        if json is not None:
            headers["Content-Type"] = "application/json"
        resp = await self._client.request(
            method, url, headers=headers, params=params, json=json
        )
        if resp.status_code >= 400:
            raise KalshiAPIError(resp.status_code, resp.text)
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
            "time_in_force": "GTC",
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
