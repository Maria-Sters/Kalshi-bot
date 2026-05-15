"""Sprint 4 ad-hoc probe — verify list_settled_markets against real Kalshi.

Diagnostic for the Day 6 backfill silence: prints the first page of
`/markets?status=settled&series_ticker=KXBTC` to stdout so we can see
what Kalshi actually returns. Read-only.
"""
from __future__ import annotations

import asyncio
import sys

from phantom.auth import KalshiSigner
from phantom.config import load
from phantom.kalshi.discovery import list_settled_markets
from phantom.kalshi.historical import get_historical_cutoff
from phantom.kalshi.rest import KalshiREST
from phantom.logging import configure_logging


async def main() -> int:
    settings = load()
    configure_logging(level=settings.log_level)

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    async with KalshiREST(settings.rest_base, signer) as rest:
        print("Probing /historical/cutoff ...", flush=True)
        try:
            cutoff = await get_historical_cutoff(rest)
            print(f"  market_settled_ms = {cutoff.market_settled_ms}", flush=True)
            print(f"  trades_created_ms = {cutoff.trades_created_ms}", flush=True)
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}", flush=True)

        print(
            "\nProbing /markets?status=settled&series_ticker=KXBTC&limit=5 ...",
            flush=True,
        )
        try:
            page, cursor = await list_settled_markets(
                rest, series_ticker="KXBTC", limit=5,
            )
            print(f"  candidates returned: {len(page)}", flush=True)
            for c in page[:5]:
                print(
                    f"    {c.ticker}  status={c.status}  "
                    f"close={c.close_time}",
                    flush=True,
                )
            print(f"  next_cursor: {cursor!r}", flush=True)
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}", flush=True)

        # Test the timestamp filter — does the server actually apply it?
        # 2024-01-01 → 2024-02-01 should return zero KXBTC markets (KXBTC
        # didn't exist that far back AFAIK).
        min_ts_2024 = 1704067200  # 2024-01-01 UTC
        max_ts_2024 = 1706745600  # 2024-02-01 UTC
        print(
            f"\nProbing /markets with min_settled_ts={min_ts_2024} "
            f"max_settled_ts={max_ts_2024} ...",
            flush=True,
        )
        try:
            page, cursor = await list_settled_markets(
                rest, series_ticker="KXBTC", limit=5,
                min_settled_ts=min_ts_2024,
                max_settled_ts=max_ts_2024,
            )
            print(f"  candidates returned: {len(page)}", flush=True)
            for c in page[:3]:
                print(
                    f"    {c.ticker}  status={c.status}  "
                    f"close={c.close_time}",
                    flush=True,
                )
            print(f"  next_cursor: {cursor!r}", flush=True)
            print(
                "  -> if 5 returned with close_time in 2026, server "
                "is IGNORING the timestamp filter",
                flush=True,
            )
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
