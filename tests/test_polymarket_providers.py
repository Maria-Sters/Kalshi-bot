"""Tests for polymarket_swarm.providers (the free keyless adapters).

DuckDuckGo is exercised with a monkeypatched DDGS (no live network);
Ollama with httpx.MockTransport against the OpenAI-compatible shape.
"""
from __future__ import annotations

import asyncio
import json
from typing import ClassVar

import httpx
import pytest

import polymarket_swarm.providers as providers
from polymarket_swarm.models import SearchResult
from polymarket_swarm.providers import DuckDuckGoSearchProvider, OllamaLLMClient

# -------------------- DuckDuckGoSearchProvider --------------------


class _FakeDDGS:
    rows: ClassVar[list[dict]] = [
        {"title": "Reuters", "href": "https://r.com", "body": "strikes reported"},
    ]
    calls: ClassVar[list[dict]] = []

    def text(self, query, **kwargs):
        _FakeDDGS.calls.append({"query": query, **kwargs})
        return list(self.rows)


def test_ddg_provider_maps_rows_to_search_results(monkeypatch) -> None:
    _FakeDDGS.calls = []
    monkeypatch.setattr(providers, "DDGS", _FakeDDGS)
    out = asyncio.run(DuckDuckGoSearchProvider().search("us iran", max_results=3))
    assert len(out) == 1
    assert isinstance(out[0], SearchResult)
    assert out[0].title == "Reuters"
    assert out[0].url == "https://r.com"  # href -> url
    assert out[0].snippet == "strikes reported"  # body -> snippet
    assert _FakeDDGS.calls[0]["query"] == "us iran"
    assert _FakeDDGS.calls[0]["max_results"] == 3


def test_ddg_provider_failure_returns_empty(monkeypatch) -> None:
    class _Raising:
        def text(self, query, **kwargs):
            raise RuntimeError("rate limited")

    monkeypatch.setattr(providers, "DDGS", _Raising)
    assert asyncio.run(DuckDuckGoSearchProvider().search("x")) == []


def test_ddg_provider_skips_non_dict_rows(monkeypatch) -> None:
    class _Weird:
        def text(self, query, **kwargs):
            return [None, {"title": "A", "href": "u", "body": "b"}, "junk"]

    monkeypatch.setattr(providers, "DDGS", _Weird)
    out = asyncio.run(DuckDuckGoSearchProvider().search("x"))
    assert [r.title for r in out] == ["A"]


# -------------------- OllamaLLMClient --------------------


def _ollama(handler) -> OllamaLLMClient:
    transport = httpx.MockTransport(handler)
    return OllamaLLMClient(http_client=httpx.AsyncClient(transport=transport))


def test_ollama_complete_returns_content_and_sends_openai_payload() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "PROBABILITY: 0.42\n"}}]},
        )

    out = asyncio.run(_ollama(handler).complete(system="sys", prompt="usr"))
    assert out == "PROBABILITY: 0.42"
    assert seen["path"] == "/v1/chat/completions"
    body = seen["body"]
    assert body["model"] == "llama3"
    assert body["stream"] is False
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["messages"][1] == {"role": "user", "content": "usr"}


def test_ollama_strips_think_blocks() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {
            "content": "<think>reasoning says 0.99</think>\nPROBABILITY: 0.30",
        }}]})

    out = asyncio.run(_ollama(handler).complete(system="s", prompt="p"))
    assert out == "PROBABILITY: 0.30"  # think block (and its 0.99) stripped


def test_ollama_bad_shape_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    with pytest.raises(ValueError, match="Ollama"):
        asyncio.run(_ollama(handler).complete(system="s", prompt="p"))


def test_ollama_http_error_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_ollama(handler).complete(system="s", prompt="p"))


def test_ollama_aclose_does_not_close_injected_client() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={}),
    ))
    asyncio.run(OllamaLLMClient(http_client=http).aclose())
    assert http.is_closed is False
