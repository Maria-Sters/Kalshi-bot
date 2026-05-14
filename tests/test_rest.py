from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from phantom.auth import KalshiSigner, canonical_string
from phantom.kalshi.rest import KalshiAPIError, KalshiREST

DEMO_BASE = "https://demo-api.kalshi.co/trade-api/v2"


@pytest.fixture(scope="module")
def keypair() -> tuple[bytes, rsa.RSAPublicKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem, key.public_key()


def _verify_kalshi_signature(
    pub: rsa.RSAPublicKey, request: httpx.Request, expected_path: str
) -> None:
    sig_b64 = request.headers["KALSHI-ACCESS-SIGNATURE"]
    ts = int(request.headers["KALSHI-ACCESS-TIMESTAMP"])
    expected = canonical_string(ts, request.method, expected_path)
    pub.verify(
        base64.b64decode(sig_b64),
        expected,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256.digest_size),
        hashes.SHA256(),
    )


async def test_get_balance_signs_exact_request_path(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, pub = keypair
    signer = KalshiSigner("kid", pem)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"balance": 12345, "payout": 0})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        balance = await rest.get_balance()

    assert balance.balance_cents == 12345
    assert len(captured) == 1
    req = captured[0]
    assert req.url.path == "/trade-api/v2/portfolio/balance"
    assert req.headers["KALSHI-ACCESS-KEY"] == "kid"
    _verify_kalshi_signature(pub, req, "/trade-api/v2/portfolio/balance")


async def test_query_params_do_not_change_signed_path(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """Kalshi excludes query string from the signature.

    Whether or not we pass params, the signed path must be identical and
    must equal the URL path (not the full URL with query).
    """
    pem, pub = keypair
    signer = KalshiSigner("kid", pem)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"balance": 0, "payout": 0})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        await rest._request("GET", "/portfolio/balance", params={"limit": 5, "cursor": "abc"})

    req = captured[0]
    assert req.url.path == "/trade-api/v2/portfolio/balance"
    assert req.url.query == b"limit=5&cursor=abc"
    _verify_kalshi_signature(pub, req, "/trade-api/v2/portfolio/balance")


async def test_base_url_with_trailing_slash_still_signs_correctly(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, pub = keypair
    signer = KalshiSigner("kid", pem)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"balance": 0, "payout": 0})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE + "/", signer, transport=transport) as rest:
        await rest.get_balance()

    req = captured[0]
    assert req.url.path == "/trade-api/v2/portfolio/balance"
    _verify_kalshi_signature(pub, req, "/trade-api/v2/portfolio/balance")


async def test_place_order_signs_post_with_correct_path_and_body(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, pub = keypair
    signer = KalshiSigner("kid", pem)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200, json={"order": {"order_id": "ord_123", "status": "resting"}}
        )

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        placed = await rest.place_order(
            ticker="KXBTC-X",
            side="yes",
            action="buy",
            count=1,
            price_cents=1,
            client_order_id="fixed-cid",
        )

    assert placed.order_id == "ord_123"
    assert placed.client_order_id == "fixed-cid"
    req = captured[0]
    assert req.method == "POST"
    assert req.url.path == "/trade-api/v2/portfolio/orders"
    body = json.loads(req.content)
    assert body == {
        "ticker": "KXBTC-X",
        "client_order_id": "fixed-cid",
        "side": "yes",
        "action": "buy",
        "type": "limit",
        "count": 1,
        "time_in_force": "GTC",
        "yes_price": 1,
    }
    _verify_kalshi_signature(pub, req, "/trade-api/v2/portfolio/orders")


async def test_place_order_no_side_uses_no_price(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, _ = keypair
    signer = KalshiSigner("kid", pem)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"order": {"order_id": "x", "status": "x"}})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        await rest.place_order(
            ticker="T", side="no", action="buy", count=1, price_cents=42,
            client_order_id="c",
        )
    body = json.loads(captured[0].content)
    assert body["no_price"] == 42
    assert "yes_price" not in body


async def test_place_order_raises_if_response_missing_order_id(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, _ = keypair
    signer = KalshiSigner("kid", pem)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"order": {"status": "rejected"}})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        with pytest.raises(KalshiAPIError, match="no order_id"):
            await rest.place_order(
                ticker="T", side="yes", action="buy", count=1, price_cents=1,
            )


async def test_cancel_order_signs_delete_with_path_including_id(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, pub = keypair
    signer = KalshiSigner("kid", pem)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"order": {"order_id": "ord_xyz"}})

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        await rest.cancel_order("ord_xyz")

    req = captured[0]
    assert req.method == "DELETE"
    assert req.url.path == "/trade-api/v2/portfolio/orders/ord_xyz"
    _verify_kalshi_signature(pub, req, "/trade-api/v2/portfolio/orders/ord_xyz")


def test_rest_rejects_http_base_url(keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    pem, _ = keypair
    signer = KalshiSigner("kid", pem)
    with pytest.raises(ValueError, match="base_url must be https"):
        KalshiREST("http://demo-api.kalshi.co/trade-api/v2", signer)


async def test_http_error_raises_kalshi_api_error(
    keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, _ = keypair
    signer = KalshiSigner("kid", pem)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    transport = httpx.MockTransport(handler)
    async with KalshiREST(DEMO_BASE, signer, transport=transport) as rest:
        with pytest.raises(KalshiAPIError) as exc_info:
            await rest.get_balance()
    assert exc_info.value.status_code == 401


def test_place_order_validates_price_range(keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    pem, _ = keypair
    signer = KalshiSigner("kid", pem)

    async def call(p: int) -> Any:
        async with KalshiREST(DEMO_BASE, signer) as rest:
            await rest.place_order(
                ticker="T", side="yes", action="buy", count=1, price_cents=p
            )

    import asyncio

    for bad in (0, 100, -1, 101):
        with pytest.raises(ValueError, match="price_cents"):
            asyncio.run(call(bad))


def test_cancel_order_validates_id(keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    import asyncio

    pem, _ = keypair
    signer = KalshiSigner("kid", pem)

    async def call() -> None:
        async with KalshiREST(DEMO_BASE, signer) as rest:
            await rest.cancel_order("")

    with pytest.raises(ValueError, match="order_id"):
        asyncio.run(call())
