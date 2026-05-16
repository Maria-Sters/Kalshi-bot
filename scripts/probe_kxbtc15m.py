"""Sprint 4 Day 8 ad-hoc probe — KXBTC15M predicate + trade-distribution check.

The 1-hour T-prefix KXBTC universe came up empty for tradeable signal
(98.3% of trades at 1-9c). Before scoping a pivot to the 15-minute series
we need to know:

  1. Does each KXBTC15M market carry a per-ticker numeric threshold (like
     T-prefix did via the trailing `-T<price>` token), or is the YES/NO
     predicate baked into the series (e.g., "BTC up this 15m")?
  2. If it is per-ticker — where does the threshold live? `floor_strike`,
     `cap_strike`, `yes_sub_title`, ticker substring?
  3. Do KXBTC15M trades show a more realistic price distribution
     (meaningful pre-resolution mid-prices, not just 1-9c terminal flips)?

This script is READ-ONLY. It hits production Kalshi (because the operator
already flipped PHANTOM_ENV=prod for the Day 7(b) backfill) and prints
the first page of settled KXBTC15M markets *with the raw payload fields
we care about for predicate inference*, plus a small trades sample on
2 of them.
"""
from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from phantom.auth import KalshiSigner
from phantom.config import load
from phantom.kalshi.rest import KalshiREST
from phantom.logging import configure_logging

# Fields most informative for "what is the YES predicate?".
PREDICATE_FIELDS = (
    "ticker",
    "event_ticker",
    "title",
    "subtitle",
    "yes_sub_title",
    "no_sub_title",
    "rules_primary",
    "floor_strike",
    "cap_strike",
    "strike_type",
    "settlement_value",
    "result",
    "status",
    "close_time",
    "expiration_time",
    "category",
)


def _pick(d: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: d.get(k) for k in keys if k in d}


async def main() -> int:
    settings = load()
    configure_logging(level=settings.log_level)

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    async with KalshiREST(settings.rest_base, signer) as rest:
        print(f"PHANTOM_ENV base = {settings.rest_base}", flush=True)
        print(
            "\n=== /markets?series_ticker=KXBTC15M&status=settled&limit=10 ===",
            flush=True,
        )
        data = await rest._request(
            "GET", "/markets",
            params={
                "series_ticker": "KXBTC15M",
                "status": "settled",
                "limit": 10,
            },
        )
        raw = data.get("markets") if isinstance(data, dict) else None
        if not isinstance(raw, list) or not raw:
            print("  no markets returned. Series may not exist or "
                  "may have no settled markets in the rolling cutoff.",
                  flush=True)
            return 1

        print(f"  count: {len(raw)}", flush=True)
        for i, m in enumerate(raw):
            print(f"\n  --- market {i} ---", flush=True)
            print(json.dumps(_pick(m, PREDICATE_FIELDS), indent=2,
                             default=str), flush=True)

        # Pick one NO-resolved and one YES-resolved market and pull a
        # wide trade window. Default ordering is time-descending; we
        # need to page back to see whether pre-resolution prices show
        # bidirectional discovery or whether everything is terminal-flip.
        first_no = next(
            (m for m in raw if str(m.get("result", "")).lower() == "no"),
            None,
        )
        first_yes = next(
            (m for m in raw if str(m.get("result", "")).lower() == "yes"),
            None,
        )
        sample_markets = [m for m in (first_no, first_yes) if m is not None]
        sample_tickers = [m["ticker"] for m in sample_markets if "ticker" in m]
        sample_results = {
            m["ticker"]: m.get("result") for m in sample_markets
            if "ticker" in m
        }
        for tk in sample_tickers:
            r = sample_results.get(tk, "?")
            print(
                f"\n=== /markets/trades?ticker={tk} (paged) "
                f"[resolved={r}] ===",
                flush=True,
            )
            collected: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(10):  # cap at 10 pages * 100 = 1000
                params: dict[str, Any] = {"ticker": tk, "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                trades_data = await rest._request(
                    "GET", "/markets/trades", params=params,
                )
                trades = (
                    trades_data.get("trades")
                    if isinstance(trades_data, dict)
                    else None
                )
                if not isinstance(trades, list) or not trades:
                    break
                collected.extend(trades)
                cursor = (
                    trades_data.get("cursor")
                    if isinstance(trades_data, dict)
                    else None
                )
                if not cursor:
                    break
            if not collected:
                print("  no trades returned", flush=True)
                continue
            print(f"  trades pulled: {len(collected)}", flush=True)

            # Yes price distribution (decimal-dollars schema).
            yes_prices_d: list[float] = []
            for t in collected:
                v = t.get("yes_price_dollars")
                if v is None:
                    v = t.get("yes_price")
                if v is None:
                    continue
                try:
                    yes_prices_d.append(float(v))
                except (TypeError, ValueError):
                    continue
            if yes_prices_d:
                # Convert any legacy integer-cents to dollars for the histogram.
                norm = [p / 100 if p > 1.0 else p for p in yes_prices_d]
                buckets = [0] * 10  # 0.0-0.1, 0.1-0.2, ..., 0.9-1.0
                for p in norm:
                    idx = min(int(p * 10), 9)
                    buckets[idx] += 1
                print("  yes_price decile distribution (dollars):", flush=True)
                for i, c in enumerate(buckets):
                    lo = i * 0.1
                    hi = (i + 1) * 0.1
                    bar = "#" * min(40, c)
                    print(
                        f"    {lo:0.1f}-{hi:0.1f}  {c:5d}  {bar}",
                        flush=True,
                    )

            # Time spread — first vs last trade time.
            times = [
                t.get("created_time")
                for t in collected
                if isinstance(t.get("created_time"), str)
            ]
            if times:
                times.sort()
                print(f"  earliest trade: {times[0]}", flush=True)
                print(f"  latest trade:   {times[-1]}", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
