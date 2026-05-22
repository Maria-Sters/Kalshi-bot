"""Real-time intelligence gathering.

Turns a market question into current, citable context by querying a
search/news backend (Perplexity, Tavily, ...) and condensing the results.
The backend is abstracted behind the `SearchProvider` protocol so the
gatherer is provider-agnostic and the concrete adapter can be swapped or
mocked freely.

The gatherer logic (query construction + result packaging) is implemented
and tested against the `SearchProvider` protocol; only a concrete vendor
adapter (`TavilyProvider` / `PerplexityProvider`) is deferred until a key is
chosen. `gather` therefore requires a provider to be supplied.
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

        v1 uses the question with collapsed whitespace and the trailing '?'
        removed — already a strong query, since prediction-market questions
        read like search queries ("Will the U.S. invade Iran before 2027?").
        Entity extraction and recency hints (e.g. the resolution date) are a
        future, possibly LLM-assisted, refinement.
        """
        return " ".join(market.question.split()).rstrip("?").strip()

    async def gather(self, market: BinaryMarket) -> MarketIntelligence:
        """Gather real-time context for `market`.

        Builds a query, calls the configured `SearchProvider`, and packages
        the hits as `MarketIntelligence`. Does NOT raise on an empty result
        set (returns intelligence with no sources, so the swarm can note the
        absence of signal). Raises `RuntimeError` if no provider is set — the
        gatherer is provider-agnostic but cannot run without one.

        `summary` is left empty here; LLM condensation of the sources is a
        later step.
        """
        if self.provider is None:
            raise RuntimeError("IntelligenceGatherer requires a SearchProvider")
        query = self.build_query(market)
        results = await self.provider.search(query, max_results=self.max_results)
        return MarketIntelligence(
            market_id=market.market_id,
            query=query,
            summary="",
            sources=tuple(results),
            provider=type(self.provider).__name__,
        )
