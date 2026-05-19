"""Cross-bin completeness arb probe for KXBTC B-prefix.

THESIS: B-prefix bins partition the outcome space. Exactly one bin's
YES will settle at $1; all others settle at $0. If markets are
efficient, the sum of all YES_bid prices across bins should be <= $1
(spread on the buy side) and sum of all YES_ask prices should be
>= $1 (spread on the sell side). When sum(yes_bid) > $1 OR
sum(yes_ask) < $1, there's a cross-bin arbitrage.

Sprint 5 Day 7 first probe of the (b)-universe pivot. Run against
prod live, fetches the orderbook for every active bin of a single
event at approximately one instant in time and computes the sums.
A 1c arb opportunity over 50 bins is 50c on $1 of bet - substantial.
Read-only (no order placement, no writes).

Empirical result first run (2026-05-18, event KXBTC-26MAY1821, 118 bins):
  SUM(yes_bid) = $0.89  (11c below $1.00 - bid-side market-maker spread)
  SUM(yes_ask) = $3.73  ($2.73 above $1.00 - wide asks on far-out bins)
  No cross-bin arb exists at this instant - market makers close the gap.
  Near-spot bins have realistic 1-3c spreads.

The probe runs in ~30s (~120 sequential REST calls). Output is one
event's summary plus a printout of all bins with yes_bid >= 5c
(the "near-spot" cluster where real markets live).
"""
from __future__ import annotations

import asyncio
from collections import defaultdict

from phantom.auth import KalshiSigner
from phantom.config import load
from phantom.kalshi.discovery import list_active_markets
from phantom.kalshi.rest import KalshiREST


def _ob_to_best(orderbook_fp: dict) -> tuple[float | None, float | None]:
    """Extract (best_yes_bid, best_yes_ask) from one bin's orderbook.

    Kalshi orderbook_fp shape: {"yes_dollars": [[price, qty], ...],
                                "no_dollars":  [[price, qty], ...]}
    - best_yes_bid = max(yes_dollars prices)
    - best_yes_ask = 1 - max(no_dollars prices) = 100c - best_no_bid
    """
    yes_levels = orderbook_fp.get("yes_dollars") or []
    no_levels = orderbook_fp.get("no_dollars") or []

    yes_bid: float | None = None
    for entry in yes_levels:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                p = float(entry[0])
                if yes_bid is None or p > yes_bid:
                    yes_bid = p
            except (TypeError, ValueError):
                continue

    no_bid: float | None = None
    for entry in no_levels:
        if isinstance(entry, list) and len(entry) >= 2:
            try:
                p = float(entry[0])
                if no_bid is None or p > no_bid:
                    no_bid = p
            except (TypeError, ValueError):
                continue

    yes_ask = 1.0 - no_bid if no_bid is not None else None
    return yes_bid, yes_ask


async def probe_event(rest: KalshiREST, event_ticker: str) -> dict:
    """Fetch every bin's orderbook for one event and compute the cross-bin sums."""
    # Enumerate the event's bins.
    cands = await list_active_markets(
        rest, series_ticker="KXBTC", limit=200,
    )
    # Match the event prefix
    bins = [
        c for c in cands
        if c.ticker.startswith(event_ticker + "-B")
    ]
    print(f"event {event_ticker}: {len(bins)} active B-prefix bins")
    if not bins:
        return {}

    # Fetch orderbook for every bin (sequential, ~10 req/sec safe)
    yes_bids: list[tuple[str, float, float | None, float | None]] = []
    for c in bins:
        try:
            raw = await rest._request(
                "GET", f"/markets/{c.ticker}/orderbook",
            )
        except Exception as exc:
            print(f"  error fetching {c.ticker}: {exc}")
            continue
        ob = raw.get("orderbook_fp") if isinstance(raw, dict) else None
        if not isinstance(ob, dict):
            continue
        yb, ya = _ob_to_best(ob)
        yes_bids.append((c.ticker, c.floor_strike or 0.0, yb, ya))

    # Sort by floor_strike
    yes_bids.sort(key=lambda x: x[1])
    # Compute aggregates
    bids_present = [x for x in yes_bids if x[2] is not None]
    asks_present = [x for x in yes_bids if x[3] is not None]
    sum_bids = sum(x[2] for x in bids_present)
    sum_asks = sum(x[3] for x in asks_present)
    print(f"\n  bins with yes_bid: {len(bids_present)} of {len(bins)}")
    print(f"  bins with yes_ask: {len(asks_present)} of {len(bins)}")
    print(f"  SUM(yes_bid) = ${sum_bids:.4f}  (would be $1.00 if perfect)")
    print(f"  SUM(yes_ask) = ${sum_asks:.4f}  (would be $1.00 if perfect)")
    print(
        f"  arb signal: sum_bid > 1.0 means BUY ALL YES (sell event) "
        f"for guaranteed profit of ${sum_bids - 1.0:.4f}"
    )
    print(
        f"              sum_ask < 1.0 means SELL ALL YES (buy event) "
        f"for guaranteed profit of ${1.0 - sum_asks:.4f}"
    )

    # Print the bins with non-trivial yes_bid (>= 0.05)
    print("\n  Bins with yes_bid >= $0.05 (likely-near-spot):")
    for ticker, floor, yb, ya in yes_bids:
        if yb is None or yb < 0.05:
            continue
        if ya is not None:
            print(
                f"    {ticker:48} floor=${floor:>10,.0f}  "
                f"yes_bid=${yb:.4f}  yes_ask=${ya:.4f}"
            )
        else:
            print(
                f"    {ticker:48} floor={floor}  yes_bid={yb}  yes_ask=None"
            )

    return {
        "event": event_ticker,
        "n_bins": len(bins),
        "sum_yes_bid": sum_bids,
        "sum_yes_ask": sum_asks,
        "n_bids": len(bids_present),
        "n_asks": len(asks_present),
    }


async def main():
    settings = load()
    print(f"env={settings.env.value}")
    signer = KalshiSigner(
        settings.kalshi_api_key_id, settings.private_key_pem(),
    )
    async with KalshiREST(settings.rest_base, signer) as rest:
        # Find the active KXBTC event with the most bins (closest to spot)
        cands = await list_active_markets(
            rest, series_ticker="KXBTC", limit=200,
        )
        by_event: dict[str, int] = defaultdict(int)
        for c in cands:
            if "-B" in c.ticker:
                event_key = "-".join(c.ticker.split("-")[:-1])
                by_event[event_key] += 1
        if not by_event:
            print("NO ACTIVE B-PREFIX EVENTS")
            return
        for event, n in sorted(by_event.items(), key=lambda x: -x[1]):
            print(f"  event {event}: {n} active bins")
        print()
        # Probe the event with the MOST bins (most-resolved across the price range)
        top_event = max(by_event.items(), key=lambda x: x[1])[0]
        await probe_event(rest, top_event)


if __name__ == "__main__":
    asyncio.run(main())
