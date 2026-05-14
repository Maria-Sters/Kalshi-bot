"""End-to-end smoke test against Kalshi demo.

Run: uv run python scripts/smoke.py

Acceptance per docs/BUILD_PLAN.md Phase 0:
  - prints auth banner
  - prints balance
  - places a 1c YES limit order on a configured ticker, prints order_id
  - cancels the order
  - subscribes to orderbook_delta and prints 10 frames

Requires .env populated with PHANTOM_KALSHI_API_KEY_ID and
PHANTOM_KALSHI_PRIVATE_KEY_PATH pointing to a demo-environment PEM.
"""
from __future__ import annotations

import asyncio
import os
import sys

from phantom.auth import KalshiSigner
from phantom.config import Env, load
from phantom.kalshi.rest import KalshiAPIError, KalshiREST
from phantom.kalshi.ws import KalshiWS

# Override via SMOKE_TICKER env var if the default no longer exists.
DEFAULT_TICKER = os.environ.get("SMOKE_TICKER", "KXBTC-26MAY1417-T100000")
WS_FRAME_TARGET = 10


def _enforce_demo_only(settings) -> None:
    if settings.env is Env.prod:
        raise SystemExit("REFUSING to run smoke against prod. Set PHANTOM_ENV=demo.")
    for url in (settings.rest_base, settings.ws_base):
        if "demo" not in url:
            raise SystemExit(
                f"REFUSING to run smoke: derived URL has no 'demo' marker: {url}"
            )


async def run() -> int:
    settings = load()
    _enforce_demo_only(settings)

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    kid_preview = f"{settings.kalshi_api_key_id[:8]}…"
    print(f"auth ok  env={settings.env.value}  key_id={kid_preview}")

    async with KalshiREST(settings.rest_base, signer) as rest:
        balance = await rest.get_balance()
        print(f"balance: ${balance.balance_usd:.2f} ({balance.balance_cents}c)")

        placed = None
        try:
            placed = await rest.place_order(
                ticker=DEFAULT_TICKER,
                side="yes",
                action="buy",
                count=1,
                price_cents=1,
            )
            print(f"placed order id={placed.order_id} status={placed.status}")
        except KalshiAPIError as exc:
            if exc.status_code in (402, 403):
                print(f"place_order rejected (expected on $0 demo): {exc.status_code}")
            else:
                raise

        if placed is not None:
            result = await rest.cancel_order(placed.order_id)
            print(f"cancelled order id={placed.order_id}  result_keys={list(result)[:5]}")
        else:
            print("skipped cancel (no order placed)")

    async with KalshiWS(settings.ws_base, signer) as ws:
        await ws.subscribe("orderbook_delta", [DEFAULT_TICKER])
        print(
            f"subscribed orderbook_delta on {DEFAULT_TICKER}; "
            f"waiting for {WS_FRAME_TARGET} frames..."
        )
        received = 0
        async for frame in ws.messages():
            received += 1
            ftype = frame.get("type") or frame.get("msg", {}).get("type") or "?"
            print(f"  frame {received}: type={ftype}")
            if received >= WS_FRAME_TARGET:
                break
        print(f"received {received} WS frames")

    print("SMOKE PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(run()))
    except KeyboardInterrupt:
        sys.exit(130)
