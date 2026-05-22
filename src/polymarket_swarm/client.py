"""Polymarket market-data client.

Fetches live, active binary (YES/NO) event markets. A thin async wrapper
over Polymarket's public REST surface (the Gamma markets API for
discovery + the CLOB API for live prices/order books).

SCAFFOLD ONLY (Sprint 6): the network methods raise `NotImplementedError`.
This module fixes the *contract* the rest of the pipeline depends on —
what a market looks like and how we ask for active ones — so the data
flow can be reviewed before any live integration is built.
"""
from __future__ import annotations

from typing import Any

from polymarket_swarm.models import BinaryMarket

# Polymarket public endpoints (recorded here for the eventual implementation;
# unused while the client is a scaffold).
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"


class PolymarketClient:
    """Async client for discovering active Polymarket binary markets.

    Parameters
    ----------
    gamma_base:
        Base URL for the Gamma markets/discovery API.
    clob_base:
        Base URL for the CLOB price/order-book API.
    http_client:
        An injected async HTTP client (e.g. `httpx.AsyncClient`). Kept as
        `Any` for now so the scaffold carries no hard HTTP dependency;
        the concrete implementation will narrow this.
    timeout_seconds:
        Per-request timeout for the eventual implementation.
    """

    def __init__(
        self,
        *,
        gamma_base: str = GAMMA_API_BASE,
        clob_base: str = CLOB_API_BASE,
        http_client: Any | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.gamma_base = gamma_base
        self.clob_base = clob_base
        self._http = http_client
        self.timeout_seconds = timeout_seconds

    async def fetch_active_markets(
        self,
        *,
        limit: int = 100,
        min_liquidity_usd: float = 0.0,
    ) -> list[BinaryMarket]:
        """Return active, tradeable binary markets, newest/most-liquid first.

        The implementation will query the Gamma API for `active=true,
        closed=false` markets, keep only two-outcome YES/NO markets, join
        live YES/NO prices from the CLOB, and project each into a
        `BinaryMarket`. `limit` caps the result count; `min_liquidity_usd`
        drops thin books up front.

        Returns an empty list if nothing qualifies. Raises on transport
        errors in the real implementation.
        """
        raise NotImplementedError("Sprint 6 scaffold: live fetch not wired yet")

    async def fetch_market(self, market_id: str) -> BinaryMarket | None:
        """Fetch a single market by id with refreshed live prices.

        Returns `None` if the market does not exist or is no longer active.
        """
        raise NotImplementedError("Sprint 6 scaffold: live fetch not wired yet")

    async def aclose(self) -> None:
        """Release the underlying HTTP client, if this object owns it."""
        raise NotImplementedError("Sprint 6 scaffold: lifecycle not wired yet")
