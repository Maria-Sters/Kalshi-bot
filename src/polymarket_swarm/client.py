"""Polymarket market-data client.

Fetches live, active binary (YES/NO) event markets from Polymarket's public
Gamma API. The Gamma `/markets` response already carries YES/NO prices,
volume, liquidity, token ids, and the resolution date, so discovery needs
only Gamma; the CLOB endpoint is reserved for future order placement.

Gamma quirks handled here (verified against the live API 2026-05-21):
  - `/markets` returns a JSON LIST; `/markets/{id}` returns a single object.
  - `outcomes`, `outcomePrices`, `clobTokenIds` arrive as JSON-ENCODED
    STRINGS (e.g. '["Yes", "No"]'), not arrays - each is `json.loads`'d.
  - Binary markets have outcomes ["Yes", "No"]; YES/NO are matched by LABEL,
    not position, and non-binary markets are skipped.
  - An unknown market id returns HTTP 404 -> None.
"""
from __future__ import annotations

import json
from typing import Any

import httpx

from polymarket_swarm.models import BinaryMarket

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"


def _loads_list(raw: Any) -> list[Any]:
    """Decode a Gamma field that may be a list or a JSON-encoded string."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _as_float(raw: Any) -> float:
    """Coerce a Gamma numeric field to float, defaulting to 0.0."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _yes_no_indices(outcomes: list[Any]) -> tuple[int, int] | None:
    """Return `(yes_index, no_index)` if `outcomes` is a YES/NO pair, else None.

    Matches by label (case-insensitive) so a market that lists outcomes as
    ["No", "Yes"] still maps prices/tokens to the correct side.
    """
    yes_i: int | None = None
    no_i: int | None = None
    for i, label in enumerate(outcomes):
        normalized = str(label).strip().lower()
        if normalized == "yes":
            yes_i = i
        elif normalized == "no":
            no_i = i
    if yes_i is None or no_i is None:
        return None
    return yes_i, no_i


def parse_market(raw: dict[str, Any]) -> BinaryMarket | None:
    """Project one Gamma market object into a `BinaryMarket`.

    Returns None when the row is not a parseable binary YES/NO market:
    wrong type, missing id, non-binary outcomes, or a YES/NO index that
    falls outside the price array. Does NOT enforce active/closed - callers
    apply that policy (see `_is_active`).
    """
    if not isinstance(raw, dict):
        return None
    market_id = str(raw.get("id") or "")
    if not market_id:
        return None
    indices = _yes_no_indices(_loads_list(raw.get("outcomes")))
    if indices is None:
        return None
    yes_i, no_i = indices
    prices = _loads_list(raw.get("outcomePrices"))
    if max(yes_i, no_i) >= len(prices):
        return None
    tokens = _loads_list(raw.get("clobTokenIds"))
    return BinaryMarket(
        market_id=market_id,
        question=str(raw.get("question") or ""),
        slug=str(raw.get("slug") or ""),
        yes_price=_as_float(prices[yes_i]),
        no_price=_as_float(prices[no_i]),
        end_date_iso=str(raw.get("endDate") or raw.get("endDateIso") or ""),
        volume_usd=_as_float(raw.get("volumeNum")),
        liquidity_usd=_as_float(raw.get("liquidityNum")),
        yes_token_id=str(tokens[yes_i]) if yes_i < len(tokens) else "",
        no_token_id=str(tokens[no_i]) if no_i < len(tokens) else "",
    )


def _is_active(raw: dict[str, Any]) -> bool:
    """True iff the Gamma row is active and not closed."""
    return bool(raw.get("active")) and not bool(raw.get("closed"))


class PolymarketClient:
    """Async client for discovering active Polymarket binary markets.

    Parameters
    ----------
    gamma_base:
        Base URL for the Gamma markets/discovery API.
    clob_base:
        Base URL for the CLOB API (reserved for future order placement).
    http_client:
        An injected `httpx.AsyncClient`. If omitted, one is created lazily
        and owned by this object (closed by `aclose`); an injected client is
        never closed here.
    timeout_seconds:
        Per-request timeout for the lazily-created client.
    """

    def __init__(
        self,
        *,
        gamma_base: str = GAMMA_API_BASE,
        clob_base: str = CLOB_API_BASE,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.gamma_base = gamma_base.rstrip("/")
        self.clob_base = clob_base.rstrip("/")
        self._http = http_client
        self._owns_client = http_client is None
        self.timeout_seconds = timeout_seconds

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._http

    async def fetch_active_markets(
        self,
        *,
        limit: int = 100,
        min_liquidity_usd: float = 0.0,
        min_yes_price: float = 0.0,
        max_yes_price: float = 1.0,
        topic: str | None = None,
    ) -> list[BinaryMarket]:
        """Return active binary YES/NO markets, highest-volume first.

        Queries Gamma for `active=true, closed=false` ordered by volume,
        keeps only two-outcome YES/NO markets, and drops any below
        `min_liquidity_usd` or whose YES price falls outside
        `[min_yes_price, max_yes_price]` (the price band defaults to a no-op
        0..1 so the client stays general; the swarm narrows it to focus on
        contested markets). When `topic` is given, keeps only markets whose
        question OR slug contains it (case-insensitive substring) - a
        strictly-local niche filter, since Gamma exposes no usable native
        tags on this endpoint (`tag_slug` is silently ignored). `limit` is
        the API page size; client-side filtering means the result may be
        shorter than `limit`. Returns `[]` if nothing qualifies; raises on
        transport / non-2xx errors.
        """
        params: dict[str, Any] = {
            "active": "true",
            "closed": "false",
            "limit": int(limit),
            "order": "volumeNum",
            "ascending": "false",
        }
        resp = await self._client().get(f"{self.gamma_base}/markets", params=params)
        resp.raise_for_status()
        data = resp.json()
        rows = data if isinstance(data, list) else []
        topic_lc = topic.strip().lower() if topic else None
        markets: list[BinaryMarket] = []
        for raw in rows:
            if not isinstance(raw, dict) or not _is_active(raw):
                continue
            market = parse_market(raw)
            if market is None or market.liquidity_usd < min_liquidity_usd:
                continue
            if not min_yes_price <= market.yes_price <= max_yes_price:
                continue
            if topic_lc is not None and (
                topic_lc not in market.question.lower()
                and topic_lc not in market.slug.lower()
            ):
                continue
            markets.append(market)
        return markets

    async def fetch_market(self, market_id: str) -> BinaryMarket | None:
        """Fetch a single market by id with refreshed prices.

        Returns `None` if the market does not exist (HTTP 404), is no longer
        active/closed, or is not a binary YES/NO market.
        """
        resp = await self._client().get(f"{self.gamma_base}/markets/{market_id}")
        if resp.status_code == httpx.codes.NOT_FOUND:
            return None
        resp.raise_for_status()
        data = resp.json()
        raw = data[0] if isinstance(data, list) and data else data
        if not isinstance(raw, dict) or not _is_active(raw):
            return None
        return parse_market(raw)

    async def aclose(self) -> None:
        """Close the underlying HTTP client iff this object created it."""
        if self._http is not None and self._owns_client:
            await self._http.aclose()
            self._http = None
