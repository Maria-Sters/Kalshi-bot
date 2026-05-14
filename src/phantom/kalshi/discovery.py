"""Dynamic market discovery for Kalshi.

Phase 0 hardcoded a `DEFAULT_TICKER` in the smoke script. That ticker is
date-specific (`KXBTC-26MAY1417-T90749.99`) and goes stale within a day.
This module replaces the hardcoded default with a runtime lookup of the
most-active market in a series, so the smoke (and pool startup) doesn't
need a fresh env var every day.

C-11 from the Phase 0 Sprint 1 backlog.
"""
from __future__ import annotations

from dataclasses import dataclass

from phantom.kalshi.rest import KalshiREST
from phantom.logging import get_logger

log = get_logger(__name__)


class NoActiveMarketsError(RuntimeError):
    """Raised when the configured series has no active markets."""


@dataclass(frozen=True, slots=True)
class MarketCandidate:
    """A market returned by discovery, with the fields we care about for ranking."""

    ticker: str
    status: str
    volume: int
    open_interest: int
    close_time: str


def _candidate_from_dict(d: dict) -> MarketCandidate | None:
    """Project the Kalshi market dict into a MarketCandidate, or None if malformed."""
    ticker = d.get("ticker")
    if not ticker:
        return None
    return MarketCandidate(
        ticker=str(ticker),
        status=str(d.get("status", "")),
        volume=int(d.get("volume", 0) or 0),
        open_interest=int(d.get("open_interest", 0) or 0),
        close_time=str(d.get("close_time", "")),
    )


async def list_active_markets(
    rest: KalshiREST,
    *,
    series_ticker: str,
    limit: int = 50,
) -> list[MarketCandidate]:
    """Return all `active`-status markets in the given series.

    Kalshi's `/markets` endpoint accepts `series_ticker` and `status` filters.
    We pass `status=open` (the query-time filter) and additionally check the
    response field `status == "active"` (the runtime filter — demo markets
    appear as `initialized` before they open for trading).
    """
    data = await rest._request(
        "GET", "/markets",
        params={"series_ticker": series_ticker, "status": "open", "limit": limit},
    )
    raw = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    candidates: list[MarketCandidate] = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        cand = _candidate_from_dict(m)
        if cand is None:
            continue
        if cand.status != "active":
            continue
        candidates.append(cand)
    return candidates


async def find_active_btc_market(
    rest: KalshiREST,
    *,
    series_ticker: str = "KXBTC",
    rank_by: str = "volume",
    limit: int = 50,
) -> str:
    """Return the ticker of the most-active KXBTC market.

    Ranking strategy (`rank_by`):
      - "volume": highest volume first (default).
      - "open_interest": highest open_interest first.
      - "first": just take whichever comes back first (lowest sort cost,
        useful for demo where everything has volume=0).

    Raises `NoActiveMarketsError` if no active markets exist in the series.
    """
    candidates = await list_active_markets(
        rest, series_ticker=series_ticker, limit=limit,
    )
    if not candidates:
        raise NoActiveMarketsError(
            f"No active markets in series {series_ticker!r}"
        )

    if rank_by == "volume":
        candidates.sort(key=lambda m: m.volume, reverse=True)
    elif rank_by == "open_interest":
        candidates.sort(key=lambda m: m.open_interest, reverse=True)
    elif rank_by == "first":
        pass
    else:
        raise ValueError(f"unknown rank_by={rank_by!r}")

    chosen = candidates[0]
    log.info(
        "discovered_active_market",
        series=series_ticker,
        ticker=chosen.ticker,
        volume=chosen.volume,
        open_interest=chosen.open_interest,
        candidates=len(candidates),
        rank_by=rank_by,
    )
    return chosen.ticker
