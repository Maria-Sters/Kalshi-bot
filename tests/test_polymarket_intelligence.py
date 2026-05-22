"""Tests for polymarket_swarm.intelligence.IntelligenceGatherer.

The gatherer logic is verified against a fake `SearchProvider` (no vendor
adapter / key needed): query construction, result packaging, empty-result
tolerance, and the no-provider guard.
"""
from __future__ import annotations

import asyncio

import pytest

from polymarket_swarm.intelligence import IntelligenceGatherer
from polymarket_swarm.models import BinaryMarket, MarketIntelligence, SearchResult


def _market(question: str = "Will the U.S. invade Iran before 2027?") -> BinaryMarket:
    return BinaryMarket(
        market_id="42", question=question, slug="x",
        yes_price=0.26, no_price=0.74, end_date_iso="2027-01-01T00:00:00Z",
    )


def _result(url: str = "https://a.com") -> SearchResult:
    return SearchResult(title="t", url=url, snippet="s", relevance=0.9)


class _FakeProvider:
    def __init__(self, results: list[SearchResult]) -> None:
        self.results = results
        self.calls: list[dict] = []

    async def search(self, query: str, *, max_results: int = 5) -> list[SearchResult]:
        self.calls.append({"query": query, "max_results": max_results})
        return list(self.results)


def test_build_query_normalizes_question() -> None:
    g = IntelligenceGatherer(_FakeProvider([]))
    assert g.build_query(_market("  Will   X happen?  ")) == "Will X happen"


def test_gather_packages_sources_and_threads_max_results() -> None:
    provider = _FakeProvider([_result("https://a.com"), _result("https://b.com")])
    g = IntelligenceGatherer(provider, max_results=3)
    intel = asyncio.run(g.gather(_market()))
    assert isinstance(intel, MarketIntelligence)
    assert intel.market_id == "42"
    assert intel.query == "Will the U.S. invade Iran before 2027"
    assert len(intel.sources) == 2
    assert intel.sources[0].url == "https://a.com"
    assert intel.provider == "_FakeProvider"
    assert provider.calls[0]["max_results"] == 3
    assert provider.calls[0]["query"] == "Will the U.S. invade Iran before 2027"


def test_gather_empty_results_is_not_an_error() -> None:
    intel = asyncio.run(IntelligenceGatherer(_FakeProvider([])).gather(_market()))
    assert intel.sources == ()
    assert intel.market_id == "42"


def test_gather_without_provider_raises() -> None:
    with pytest.raises(RuntimeError, match="SearchProvider"):
        asyncio.run(IntelligenceGatherer(None).gather(_market()))
