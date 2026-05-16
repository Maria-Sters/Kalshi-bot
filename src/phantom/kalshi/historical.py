"""Historical-vs-live routing for Kalshi trade data.

Kalshi splits trade history at a rolling ~3-month cutoff. Markets and trades
older than the cutoff move from `/markets/trades` (live) to
`/historical/trades` (archive). Anything that straddles the cutoff has to
query both and merge.

This module abstracts the routing so callers (backfill scripts, backtest
harnesses) say "give me trades for ticker X between timestamps A and B"
and never have to think about which endpoint serves which range.

Sprint 4 Day 1-2 adds market enumeration: `HistoricalMarketsRouter` walks
both `/markets?status=settled` (recent) and `/historical/markets` (older)
to give callers a complete list of historical markets in a series.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from typing import Any, Literal

from phantom.kalshi.discovery import (
    MarketCandidate,
    list_historical_markets,
    list_settled_markets,
)
from phantom.kalshi.rest import KalshiAPIError, KalshiREST
from phantom.logging import get_logger

log = get_logger(__name__)


DEFAULT_CUTOFF_DAYS = 90
TradeSide = Literal["yes", "no"]


# -------------------- Sprint 4: dynamic cutoff + market enumeration --------------------

@dataclass(frozen=True, slots=True)
class HistoricalCutoff:
    """Result of `GET /historical/cutoff` (Sprint 4 Day 1-2).

    Both timestamps are epoch milliseconds. Markets settled before
    `market_settled_ms` (and their candlesticks) live on
    `/historical/markets`. Trades filled before `trades_created_ms` live
    on `/historical/trades`.
    """
    market_settled_ms: int
    trades_created_ms: int


def _parse_ts_to_ms(value: object) -> int:
    """Parse an ISO-8601 string or a numeric ms/seconds value into epoch ms."""
    if isinstance(value, int | float):
        # Heuristic: > 1e12 means ms already; else seconds.
        return int(value) if value > 1e12 else int(value * 1000)
    if isinstance(value, str):
        from datetime import datetime
        s = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            return int(datetime.fromisoformat(s).timestamp() * 1000)
        except ValueError:
            return 0
    return 0


async def get_historical_cutoff(rest: KalshiREST) -> HistoricalCutoff:
    """Query Kalshi for the current historical-vs-live cutoff timestamps.

    Replaces Sprint 1's hardcoded `DEFAULT_CUTOFF_DAYS=90` default. Kalshi
    rotates the cutoff and the actual boundary moves with it; callers that
    want exact routing should use this instead of approximating.
    """
    data = await rest._request("GET", "/historical/cutoff")
    if not isinstance(data, dict):
        return HistoricalCutoff(market_settled_ms=0, trades_created_ms=0)
    return HistoricalCutoff(
        market_settled_ms=_parse_ts_to_ms(data.get("market_settled_ts")),
        trades_created_ms=_parse_ts_to_ms(data.get("trades_created_ts")),
    )


class HistoricalMarketsRouter:
    """Enumerate ALL settled markets in a series across the cutoff (Sprint 4 Day 1-2).

    Sprint 1's `list_active_markets` only returns currently-active markets.
    For historical backfill we need every settled market in the series,
    spanning both the recent (`/markets?status=settled`) and archived
    (`/historical/markets`) sources. This class walks both, paginating
    each, and de-dupes on ticker.
    """

    def __init__(self, rest: KalshiREST) -> None:
        self._rest = rest

    async def list_all_settled(
        self,
        series_ticker: str,
        *,
        page_limit: int = 200,
        min_settled_ts: int | None = None,
        max_settled_ts: int | None = None,
    ) -> list[MarketCandidate]:
        """Return every settled market in `series_ticker`, recent + archived.

        Pagination terminates when the source returns `next_cursor=None`.
        Order is "recent first, then archived" within de-dup; callers that
        need chronological order should sort by `close_time` after.

        Sprint 4 Day 6 hotfix: `min_settled_ts` / `max_settled_ts` (epoch
        **seconds**) push date filtering to the `/markets?status=settled`
        endpoint. With KXBTC's hourly cadence + multiple thresholds per
        hour, the series accumulates ~300,000 settled markets — without
        the timestamp filter, the recent-source pagination alone takes
        15-30 minutes. `/historical/markets` doesn't support the timestamp
        filter (per the OpenAPI spec for that endpoint); historical-source
        results are filtered client-side after retrieval.

        Per-page progress is logged so operators can see enumeration tick
        instead of staring at a silent terminal.
        """
        seen: set[str] = set()
        out: list[MarketCandidate] = []

        # 1. Recent settled markets (within rolling cutoff).
        cursor: str | None = None
        recent_pages = 0
        while True:
            page, cursor = await list_settled_markets(
                self._rest,
                series_ticker=series_ticker,
                limit=page_limit,
                cursor=cursor,
                min_settled_ts=min_settled_ts,
                max_settled_ts=max_settled_ts,
            )
            recent_pages += 1
            for c in page:
                if c.ticker not in seen:
                    seen.add(c.ticker)
                    out.append(c)
            log.info(
                "historical_markets_page",
                source="settled",
                series=series_ticker,
                page=recent_pages,
                returned=len(page),
                cumulative=len(out),
                has_next=bool(cursor),
            )
            if not cursor:
                break

        # 2. Archived markets (older than the cutoff). The
        # /historical/markets endpoint doesn't accept timestamp filters
        # per the OpenAPI spec, so we paginate everything and filter the
        # results client-side if a date range was given.
        cursor = None
        historical_pages = 0
        while True:
            page, cursor = await list_historical_markets(
                self._rest,
                series_ticker=series_ticker,
                limit=page_limit,
                cursor=cursor,
            )
            historical_pages += 1
            kept = 0
            for c in page:
                if c.ticker in seen:
                    continue
                # Client-side date filter for the archived source.
                if (
                    min_settled_ts is not None
                    or max_settled_ts is not None
                ):
                    close_ms = _close_time_to_ms(c.close_time)
                    if close_ms is None:
                        continue
                    close_s = close_ms // 1000
                    if min_settled_ts is not None and close_s < min_settled_ts:
                        continue
                    if max_settled_ts is not None and close_s > max_settled_ts:
                        continue
                seen.add(c.ticker)
                out.append(c)
                kept += 1
            log.info(
                "historical_markets_page",
                source="historical",
                series=series_ticker,
                page=historical_pages,
                returned=len(page),
                kept=kept,
                cumulative=len(out),
                has_next=bool(cursor),
            )
            if not cursor:
                break

        log.info(
            "historical_markets_enumerated",
            series=series_ticker,
            total=len(out),
            recent_pages=recent_pages,
            historical_pages=historical_pages,
        )
        return out


def _close_time_to_ms(close_time: str) -> int | None:
    """Parse a Kalshi `close_time` ISO-8601 string into epoch ms."""
    if not close_time:
        return None
    s = close_time[:-1] + "+00:00" if close_time.endswith("Z") else close_time
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Trade:
    """Normalized trade — same shape regardless of which endpoint served it."""

    ticker: str
    ts_ms: int           # UTC milliseconds
    price_cents: int     # 1..99
    count: int           # number of contracts
    taker_side: TradeSide

    @property
    def ts_seconds(self) -> float:
        return self.ts_ms / 1000.0


def _price_cents_from(raw: dict[str, Any]) -> int | None:
    """Extract YES-side price in integer cents from a trade dict.

    Handles current and legacy Kalshi schemas in this lookup order:
      1. `yes_price_dollars` (string, e.g. "0.4500") — current schema
      2. `yes_price` (int cents) — legacy schema
      3. `price` (int cents) — minimal fixture shape
      4. derive from `no_price_dollars` (string) — current schema, sell-side
      5. derive from `no_price` (int cents) — legacy schema, sell-side

    Returns None if no field is present or all present fields fail to parse.
    """
    # Current schema: `yes_price_dollars` is a string like "0.4500".
    yes_dollars = raw.get("yes_price_dollars")
    if yes_dollars is not None:
        try:
            return round(float(yes_dollars) * 100)
        except (TypeError, ValueError):
            pass  # fall through

    yes_cents = raw.get("yes_price")
    if yes_cents is not None:
        try:
            return int(yes_cents)
        except (TypeError, ValueError):
            pass

    price = raw.get("price")
    if price is not None:
        try:
            return int(price)
        except (TypeError, ValueError):
            pass

    no_dollars = raw.get("no_price_dollars")
    if no_dollars is not None:
        try:
            return 100 - round(float(no_dollars) * 100)
        except (TypeError, ValueError):
            pass

    no_cents = raw.get("no_price")
    if no_cents is not None:
        try:
            return 100 - int(no_cents)
        except (TypeError, ValueError):
            pass

    return None


def _count_from(raw: dict[str, Any]) -> int | None:
    """Extract contract count from a trade dict.

    Current Kalshi schema uses `count_fp` as a decimal string (e.g. "52.00");
    legacy schema used `count` as an integer. Returns None if absent or
    unparseable.
    """
    count_fp = raw.get("count_fp")
    if count_fp is not None:
        try:
            return int(float(count_fp))
        except (TypeError, ValueError):
            pass

    count = raw.get("count")
    if count is not None:
        try:
            return int(count)
        except (TypeError, ValueError):
            pass

    return None


def _parse_trade(raw: dict[str, Any], default_ticker: str) -> Trade | None:
    """Best-effort projection of a Kalshi trade dict into our Trade type.

    Returns None if essential fields are missing.

    **Schema rotation note (discovered Sprint 4 Day 9+, 2026-05-15):**
    Kalshi's `/markets/trades` response shape changed at some point during
    Sprint 1+ development. The original parser was written against an old
    integer-cents shape; on prod today the response uses decimal-dollars
    strings. Until this fix, every parsed trade returned None because the
    expected fields (`yes_price`, `count`) weren't present — and the
    backfill silently inserted zero rows despite the endpoint responding
    correctly with real trade data.

    Current Kalshi shape (decimal-dollars strings, all observed fields):
        {"ticker": "...", "trade_id": "...",
         "yes_price_dollars": "0.4500",    ← string, dollars
         "no_price_dollars": "0.5500",     ← string, dollars
         "count_fp": "52.00",              ← string, decimal count
         "created_time": "2026-05-15T13:00:59.935573Z",
         "taker_side": "yes",
         "taker_book_side": "bid",
         "taker_outcome_side": "yes"}

    Legacy shape (integer cents — kept supported so cached payloads and
    existing fixture tests still parse):
        {"ticker": "...", "yes_price": 45, "no_price": 55, "count": 52,
         "created_time": "...", "taker_side": "yes"}

    Minimal fixture shape (used in some unit tests):
        {"ticker": "...", "ts_ms": 1715702400000, "price": 50, "count": 1,
         "side": "yes"}

    Field-by-field lookup order is documented on the helpers
    `_price_cents_from` and `_count_from`.
    """
    ticker = str(raw.get("ticker") or default_ticker)

    # Timestamp: prefer explicit ms, else parse created_time ISO.
    ts_ms = raw.get("ts_ms")
    if ts_ms is None:
        created = raw.get("created_time")
        if isinstance(created, str):
            import email.utils
            from datetime import datetime
            try:
                if created.endswith("Z"):
                    dt = datetime.fromisoformat(created[:-1] + "+00:00")
                else:
                    dt = datetime.fromisoformat(created)
                ts_ms = int(dt.astimezone(UTC).timestamp() * 1000)
            except ValueError:
                try:
                    dt = email.utils.parsedate_to_datetime(created)
                    ts_ms = int(dt.timestamp() * 1000)
                except (TypeError, ValueError):
                    return None
    if ts_ms is None:
        return None

    price = _price_cents_from(raw)
    if price is None:
        return None

    count = _count_from(raw)
    if count is None:
        return None

    side = raw.get("taker_side") or raw.get("side") or "yes"
    if side not in ("yes", "no"):
        side = "yes"

    try:
        return Trade(
            ticker=ticker,
            ts_ms=int(ts_ms),
            price_cents=int(price),
            count=int(count),
            taker_side=side,
        )
    except (TypeError, ValueError):
        return None


class HistoricalRouter:
    """Decides which Kalshi endpoint to query for a given time range.

    Cutoff: trades older than `cutoff_days` (default 90) live on the
    historical endpoint. Trades newer than that live on the live endpoint.
    Ranges that straddle the cutoff query both endpoints and merge.

    The clock is injectable so tests can pin "now" to a deterministic value.
    """

    def __init__(
        self,
        rest: KalshiREST,
        *,
        cutoff_days: int = DEFAULT_CUTOFF_DAYS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if cutoff_days < 1:
            raise ValueError(f"cutoff_days must be >=1, got {cutoff_days}")
        self._rest = rest
        self._cutoff_seconds = cutoff_days * 86400
        self._clock = clock or time.time

    def cutoff_ms(self) -> int:
        """Compute the live/historical boundary as Unix ms."""
        return int((self._clock() - self._cutoff_seconds) * 1000)

    async def get_trades(
        self,
        ticker: str,
        start_ms: int,
        end_ms: int,
    ) -> list[Trade]:
        """Return all trades for `ticker` in [start_ms, end_ms] (inclusive).

        Automatically dispatches to live / historical / both based on where
        the range falls relative to the cutoff. Duplicates at the boundary
        are removed via (ticker, ts_ms, price_cents, taker_side) dedup.
        """
        if start_ms > end_ms:
            raise ValueError(f"start_ms ({start_ms}) > end_ms ({end_ms})")

        cutoff = self.cutoff_ms()
        if end_ms < cutoff:
            log.debug(
                "trades_route_historical_only", ticker=ticker,
                start_ms=start_ms, end_ms=end_ms,
            )
            return await self._fetch_historical(ticker, start_ms, end_ms)
        if start_ms >= cutoff:
            log.debug(
                "trades_route_live_only", ticker=ticker,
                start_ms=start_ms, end_ms=end_ms,
            )
            return await self._fetch_live(ticker, start_ms, end_ms)

        # Straddling. Fetch both halves; dedup overlap conservatively.
        log.info(
            "trades_route_straddle", ticker=ticker,
            start_ms=start_ms, cutoff_ms=cutoff, end_ms=end_ms,
        )
        old = await self._fetch_historical(ticker, start_ms, cutoff - 1)
        new = await self._fetch_live(ticker, cutoff, end_ms)
        return _dedupe_trades(old + new)

    async def _fetch_historical(
        self, ticker: str, start_ms: int, end_ms: int
    ) -> list[Trade]:
        return await _fetch_paginated(
            self._rest,
            "/historical/trades",
            ticker=ticker,
            start_ms=start_ms,
            end_ms=end_ms,
            error_event="historical_fetch_failed",
        )

    async def _fetch_live(
        self, ticker: str, start_ms: int, end_ms: int
    ) -> list[Trade]:
        return await _fetch_paginated(
            self._rest,
            "/markets/trades",
            ticker=ticker,
            start_ms=start_ms,
            end_ms=end_ms,
            error_event="live_fetch_failed",
        )


# ---- pagination -----------------------------------------------------------

# Trade fetches from /markets/trades and /historical/trades both return up to
# `limit` items per page and a `cursor` field that, when non-empty, points at
# the next page. The Kalshi server enforces a hard 1000-per-page cap, so any
# market with more than 1000 trades in the requested time range needs cursor
# pagination — this is the case for KXBTC15M markets which routinely show
# 4000+ trades in a single 15-min window (probe-3, Sprint 4 Day 8).
#
# `max_pages` caps a single chunk at 20 pages (= 20,000 trades) to bound
# runtime for pathological responses. A KXBTC15M market hitting that cap
# would be a noteworthy outlier; we log + return what we have rather than
# loop forever.
_TRADES_PER_PAGE = 1000
_MAX_PAGES_PER_CHUNK = 20


async def _fetch_paginated(
    rest: KalshiREST,
    path: str,
    *,
    ticker: str,
    start_ms: int,
    end_ms: int,
    error_event: str,
    max_pages: int = _MAX_PAGES_PER_CHUNK,
) -> list[Trade]:
    """Page a `/trades`-style endpoint to exhaustion or `max_pages` cap.

    Sprint 5 (Sprint 4 Day 8 Option B follow-up). The pre-Sprint 5 code did
    a single request per chunk with `limit=1000`, capturing only the most
    recent ~1000 trades per market. KXBTC15M markets have 4000+ trades each
    in their 15-min window, so the pre-pagination code lost ~80% of the
    early-window data — the exact data Step 6's regime classifier would
    need to characterize wide vs tight regimes.

    On any `KalshiAPIError` during a page request, the function logs and
    returns the trades collected from earlier pages (partial result is
    better than no result for a long-running backfill). The page cap is
    cosmetic protection against pathological responses; in practice
    Kalshi's per-(ticker, 1-day-chunk) volume is well under 20K trades.
    """
    base_params: dict[str, Any] = {
        "ticker": ticker,
        "min_ts": start_ms // 1000,
        "max_ts": end_ms // 1000,
        "limit": _TRADES_PER_PAGE,
    }
    collected: list[Trade] = []
    cursor: str | None = None
    for page_num in range(max_pages):
        params = dict(base_params)
        if cursor:
            params["cursor"] = cursor
        try:
            data = await rest._request("GET", path, params=params)
        except KalshiAPIError as exc:
            log.warning(
                error_event,
                ticker=ticker,
                page=page_num,
                status=exc.status_code,
                body=exc.body[:200],
                collected_before_error=len(collected),
            )
            return collected
        page = _parse_trade_list(data, default_ticker=ticker)
        collected.extend(page)
        next_cursor = data.get("cursor") if isinstance(data, dict) else None
        if not isinstance(next_cursor, str) or not next_cursor:
            return collected
        if not page:
            # Cursor returned but page empty — treat as end-of-stream to avoid
            # an infinite loop on a misbehaving server.
            return collected
        cursor = next_cursor
    log.warning(
        "trades_fetch_hit_page_cap",
        ticker=ticker,
        max_pages=max_pages,
        collected=len(collected),
    )
    return collected


def _parse_trade_list(data: dict[str, Any], *, default_ticker: str) -> list[Trade]:
    raw = data.get("trades") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[Trade] = []
    for r in raw:
        if isinstance(r, dict):
            t = _parse_trade(r, default_ticker)
            if t is not None:
                out.append(t)
    return out


def _dedupe_trades(trades: list[Trade]) -> list[Trade]:
    """Drop exact duplicates by (ticker, ts_ms, price_cents, count, taker_side).

    Used at the cutoff boundary where both endpoints may return the same
    trades. Order is preserved (first occurrence wins).
    """
    seen: set[tuple[str, int, int, int, str]] = set()
    out: list[Trade] = []
    for t in trades:
        key = (t.ticker, t.ts_ms, t.price_cents, t.count, t.taker_side)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out
