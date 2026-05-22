"""Real-time intelligence gathering.

Turns a market question into current, citable context by querying a
search/news backend (Perplexity, Tavily, ...) and condensing the results.
The backend is abstracted behind the `SearchProvider` protocol so the
gatherer is provider-agnostic and the concrete adapter can be swapped or
mocked freely.

SCAFFOLD ONLY (Sprint 6): `gather` and the query builder raise
`NotImplementedError`; no provider is called.
"""
from __future__ import annotations

from typing import Protocol

from polymarket_swarm.models import BinaryMarket, MarketIntelligence, SearchResult


class SearchProvider(Protocol):
    """A pluggable search/news backend.

    Concrete adapters (e.g. `TavilyProvider`, `PerplexityProvider`) wrap a
    single vendor API and return normalized `SearchResult`s. Implementing
    this protocol is all the gatherer needs.
    """

    async def search(self, query: str, *, max_results: int = 5) -> list[SearchResult]:
        """Run `query` and return up to `max_results` ranked sources."""
        ...


class IntelligenceGatherer:
    """Agent that assembles `MarketIntelligence` for a market.

    Pipeline (once implemented): build a focused search query from the
    market question -> call the `SearchProvider` -> optionally condense the
    hits into a `summary` -> package everything as `MarketIntelligence`.

    Parameters
    ----------
    provider:
        The search backend. Optional in the scaffold so the object can be
        constructed for wiring/data-flow review without a live key.
    max_results:
        Sources to request per market.
    """

    def __init__(
        self,
        provider: SearchProvider | None = None,
        *,
        max_results: int = 5,
    ) -> None:
        self.provider = provider
        self.max_results = max_results

    def build_query(self, market: BinaryMarket) -> str:
        """Derive a search query from the market question.

        The real version will normalize the question, surface key entities,
        and add recency hints (e.g. the resolution date) so the provider
        returns decision-relevant, time-bounded results.
        """
        raise NotImplementedError("Sprint 6 scaffold: query construction not wired yet")

    async def gather(self, market: BinaryMarket) -> MarketIntelligence:
        """Gather real-time context for `market`.

        Builds a query, calls the provider, and returns a populated
        `MarketIntelligence` (query + sources + optional summary). Must not
        raise on an empty result set — it returns intelligence with no
        sources so the swarm can still note the absence of signal.
        """
        raise NotImplementedError("Sprint 6 scaffold: provider call not wired yet")
