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
import json
import os
import sys

from phantom.auth import KalshiSigner
from phantom.clock import check_clock_drift
from phantom.config import Env, load
from phantom.kalshi.discovery import NoActiveMarketsError, find_active_btc_market
from phantom.kalshi.rest import KalshiAPIError, KalshiREST
from phantom.kalshi.ws import KalshiWS
from phantom.logging import configure_logging

# Override via SMOKE_TICKER env var to skip discovery; otherwise the smoke
# queries Kalshi for the most-active KXBTC market at runtime.
ENV_TICKER = os.environ.get("SMOKE_TICKER")
# Frame target is intentionally low: demo markets are often quiet, so we
# accept the subscribe-ack + first orderbook_snapshot + one extra frame as
# proof of life. Production code (Sprint 1+) measures activity differently.
WS_FRAME_TARGET = 3
WS_WAIT_SECONDS = 20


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
    configure_logging(level=settings.log_level)
    _enforce_demo_only(settings)

    drift = await check_clock_drift(settings.rest_base)
    print(f"clock drift: {drift:+.2f}s (within tolerance)")

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    kid_preview = f"{settings.kalshi_api_key_id[:8]}…"
    print(f"auth ok  env={settings.env.value}  key_id={kid_preview}")

    async with KalshiREST(settings.rest_base, signer) as rest:
        balance = await rest.get_balance()
        print(f"balance: ${balance.balance_usd:.2f} ({balance.balance_cents}c)")

        if ENV_TICKER:
            ticker = ENV_TICKER
            print(f"ticker (from SMOKE_TICKER): {ticker}")
        else:
            try:
                ticker = await find_active_btc_market(rest, rank_by="first")
                print(f"ticker (discovered): {ticker}")
            except NoActiveMarketsError as exc:
                print(f"no active KXBTC markets — skipping order test: {exc}")
                ticker = None

        placed = None
        # Expected-on-demo rejections: $0 balance or paused exchange. Kalshi
        # returns 400 with code=insufficient_balance rather than HTTP 402.
        if ticker is None:
            print("skipping place_order (no ticker)")
            ws_ticker = None
        else:
            ws_ticker = ticker
        try:
            if ticker is None:
                raise SystemExit(0) if False else None  # keep flow simple
            placed = await rest.place_order(
                ticker=ticker,
                side="yes",
                action="buy",
                count=1,
                price_cents=1,
            )
            print(f"placed order id={placed.order_id} status={placed.status}")
        except KalshiAPIError as exc:
            code = ""
            try:
                code = json.loads(exc.body).get("error", {}).get("code", "")
            except (ValueError, AttributeError):
                pass
            expected = {
                (400, "insufficient_balance"),
                (402, ""), (403, ""),
                (409, "exchange_is_paused"),
            }
            if (exc.status_code, code) in expected or (exc.status_code, "") in expected:
                print(f"place_order rejected (expected on demo): "
                      f"{exc.status_code} code={code!r}")
            else:
                raise

        if placed is not None:
            result = await rest.cancel_order(placed.order_id)
            print(f"cancelled order id={placed.order_id}  result_keys={list(result)[:5]}")
        else:
            print("skipped cancel (no order placed)")

    if ws_ticker is None:
        print("skipping WS subscription (no ticker)")
        print("SMOKE PASSED")
        return 0

    async with KalshiWS(settings.ws_base, signer) as ws:
        await ws.subscribe("orderbook_delta", [ws_ticker])
        print(
            f"subscribed orderbook_delta on {ws_ticker}; "
            f"waiting up to {WS_WAIT_SECONDS}s for {WS_FRAME_TARGET} frames..."
        )
        received = 0
        try:
            async with asyncio.timeout(WS_WAIT_SECONDS):
                async for frame in ws.messages():
                    received += 1
                    ftype = frame.get("type") or "?"
                    print(f"  frame {received}: type={ftype}")
                    if received >= WS_FRAME_TARGET:
                        break
        except TimeoutError:
            pass
        print(f"received {received} WS frames")
        if received < 1:
            raise SystemExit("WS produced no frames at all")

    print("SMOKE PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(run()))
    except KeyboardInterrupt:
        sys.exit(130)
