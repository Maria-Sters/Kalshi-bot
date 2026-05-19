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
    """A market returned by discovery, with the fields we care about for ranking.

    `floor_strike` is the per-ticker strike value for KXBTC15M markets (the
    captured prior-window BRTI anchor). KXBTC T-prefix markets encode their
    strike in the ticker string itself and leave this field None.

    `cap_strike` + `strike_type` are populated for B-prefix range markets
    (Sprint 5 Day 7+): a B-prefix bin has BOTH a floor and a cap, and
    `strike_type == "between"`. For T-prefix and KXBTC15M, `cap_strike`
    is None and `strike_type` is "greater_or_equal" (or empty if the
    discovery response omitted it).
    """

    ticker: str
    status: str
    volume: int
    open_interest: int
    close_time: str
    floor_strike: float | None = None
    cap_strike: float | None = None
    strike_type: str = ""


def _candidate_from_dict(d: dict) -> MarketCandidate | None:
    """Project the Kalshi market dict into a MarketCandidate, or None if malformed."""
    ticker = d.get("ticker")
    if not ticker:
        return None
    raw_floor = d.get("floor_strike")
    floor_strike: float | None
    if isinstance(raw_floor, (int, float)) and raw_floor > 0:
        floor_strike = float(raw_floor)
    else:
        floor_strike = None
    raw_cap = d.get("cap_strike")
    cap_strike: float | None
    if isinstance(raw_cap, (int, float)) and raw_cap > 0:
        cap_strike = float(raw_cap)
    else:
        cap_strike = None
    return MarketCandidate(
        ticker=str(ticker),
        status=str(d.get("status", "")),
        volume=int(d.get("volume", 0) or 0),
        open_interest=int(d.get("open_interest", 0) or 0),
        close_time=str(d.get("close_time", "")),
        floor_strike=floor_strike,
        cap_strike=cap_strike,
        strike_type=str(d.get("strike_type", "")),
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


async def list_settled_markets(
    rest: KalshiREST,
    *,
    series_ticker: str,
    limit: int = 200,
    cursor: str | None = None,
    min_settled_ts: int | None = None,
    max_settled_ts: int | None = None,
) -> tuple[list[MarketCandidate], str | None]:
    """Return one page of settled markets in the series (within the rolling cutoff).

    Sprint 4 Day 1-2. Kalshi's `/markets` endpoint accepts `status=settled`
    for markets that have been resolved but are still in the live database
    (i.e., settled within the rolling historical cutoff — typically ~90 days).
    Older settled markets live on `/historical/markets`; see
    `list_historical_markets` for that path.

    Sprint 4 Day 6 hotfix: `min_settled_ts` and `max_settled_ts` (epoch
    **seconds**) push date filtering to the server. Per the OpenAPI spec,
    these are valid only with `status=settled` — exactly our case. Without
    them, the server returns all settled markets in close-time-descending
    order and the client paginates through 50,000+ markets; with them, the
    server returns only the requested window in one or a few pages.

    Returns `(candidates, next_cursor)`. `next_cursor` is `None` when the
    last page has been returned.
    """
    params: dict[str, str | int] = {
        "series_ticker": series_ticker,
        "status": "settled",
        "limit": limit,
    }
    if cursor:
        params["cursor"] = cursor
    if min_settled_ts is not None:
        params["min_settled_ts"] = min_settled_ts
    if max_settled_ts is not None:
        params["max_settled_ts"] = max_settled_ts
    data = await rest._request("GET", "/markets", params=params)
    candidates = _parse_markets(data)
    next_cursor = _parse_cursor(data)
    return candidates, next_cursor


async def list_historical_markets(
    rest: KalshiREST,
    *,
    series_ticker: str,
    limit: int = 200,
    cursor: str | None = None,
) -> tuple[list[MarketCandidate], str | None]:
    """Return one page of historical markets (settled before the rolling cutoff).

    Sprint 4 Day 1-2. Kalshi archives markets that settled long ago into
    `/historical/markets`. The response schema matches `/markets` (it's
    `GetMarketsResponse` per the OpenAPI spec).

    Returns `(candidates, next_cursor)`. `next_cursor` is `None` when the
    last page has been returned.
    """
    params: dict[str, str | int] = {
        "series_ticker": series_ticker,
        "limit": limit,
    }
    if cursor:
        params["cursor"] = cursor
    data = await rest._request("GET", "/historical/markets", params=params)
    candidates = _parse_markets(data)
    next_cursor = _parse_cursor(data)
    return candidates, next_cursor


def _parse_markets(data: object) -> list[MarketCandidate]:
    """Shared parser for both `/markets` and `/historical/markets` responses."""
    raw = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[MarketCandidate] = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        cand = _candidate_from_dict(m)
        if cand is not None:
            out.append(cand)
    return out


def _parse_cursor(data: object) -> str | None:
    """Extract the next-page cursor from a Kalshi paginated response.

    Empty string is treated as `None` (Kalshi returns "" to signal "no more
    pages"). Missing cursor field also treated as `None`.
    """
    if not isinstance(data, dict):
        return None
    cursor = data.get("cursor")
    if not isinstance(cursor, str) or not cursor:
        return None
    return cursor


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
