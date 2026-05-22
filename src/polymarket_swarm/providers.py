"""Free, keyless concrete adapters for the swarm's two `Protocol` seams.

  - `DuckDuckGoSearchProvider` implements `SearchProvider` (intelligence.py)
    via the keyless `ddgs` package. DDGS is synchronous, so each call runs
    in a worker thread (`asyncio.to_thread`) to keep the event loop free.
  - `OllamaLLMClient` implements `LLMClient` (swarm.py / risk.py) by POSTing
    to a local Ollama server's OpenAI-compatible `/v1/chat/completions`
    endpoint. The model runs locally (`ollama run llama3`) - no API key.

Both satisfy the existing protocols structurally, so they drop straight
into the tested `IntelligenceGatherer` / `AnalystSwarm` / `RiskManager`
without changing any of that logic (correct Kelly + robust parsers stay).

VERIFICATION: the DuckDuckGo path was live-verified against `ddgs` 9.x
(2026-05-21). The Ollama path is implemented against the documented
OpenAI-compatible API + mock-transport tests; run a local smoke after
`ollama run llama3` to confirm against your model.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx
from ddgs import DDGS

from polymarket_swarm.models import SearchResult

log = logging.getLogger(__name__)

OLLAMA_BASE_URL = "http://localhost:11434/v1"

# Reasoning models (deepseek-r1, qwen-thinking, ...) wrap chain-of-thought in
# <think>...</think>; strip it so it can't leak a stray "PROBABILITY:" line or
# number into the deterministic parsers.
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class DuckDuckGoSearchProvider:
    """`SearchProvider` backed by DuckDuckGo (keyless).

    Parameters
    ----------
    region / safesearch / timelimit:
        Passed through to `ddgs`. `timelimit` (e.g. "w"=week, "m"=month) can
        bias toward recent results; default None = no time restriction.
    """

    def __init__(
        self,
        *,
        region: str = "us-en",
        safesearch: str = "moderate",
        timelimit: str | None = None,
    ) -> None:
        self.region = region
        self.safesearch = safesearch
        self.timelimit = timelimit

    async def search(self, query: str, *, max_results: int = 5) -> list[SearchResult]:
        """Run `query` and return up to `max_results` sources.

        The blocking `ddgs` call is offloaded to a worker thread. Network /
        rate-limit failures are swallowed (logged) and yield `[]`, which the
        gatherer tolerates as "no signal".
        """
        return await asyncio.to_thread(self._search_sync, query, max_results)

    def _search_sync(self, query: str, max_results: int) -> list[SearchResult]:
        try:
            rows = DDGS().text(
                query,
                region=self.region,
                safesearch=self.safesearch,
                timelimit=self.timelimit,
                max_results=max_results,
            )
        except Exception as exc:  # network/rate-limit/parse - never fatal
            log.warning("ddg_search_failed query=%r error=%s", query, exc)
            return []
        results: list[SearchResult] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            results.append(SearchResult(
                title=str(row.get("title", "")),
                url=str(row.get("href", "")),
                snippet=str(row.get("body", "")),
                relevance=0.0,
            ))
        return results


def _extract_message(data: Any) -> str:
    """Pull the assistant message text from an OpenAI-compatible response."""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"unexpected Ollama response shape: {data!r}") from exc
    text = str(content).strip()
    return _THINK_RE.sub("", text).strip()


class OllamaLLMClient:
    """`LLMClient` backed by a local Ollama server (OpenAI-compatible API).

    No API key - the model runs locally. A generous default timeout allows
    for slow CPU/GPU inference.

    Parameters
    ----------
    model:
        Ollama model tag (e.g. "llama3", "mistral", "phi3").
    base_url:
        OpenAI-compatible base (default the local Ollama port).
    http_client:
        Optional injected `httpx.AsyncClient`; if omitted one is created
        lazily and owned (closed by `aclose`).
    """

    def __init__(
        self,
        *,
        model: str = "llama3",
        base_url: str = OLLAMA_BASE_URL,
        temperature: float = 0.3,
        timeout_seconds: float = 600.0,  # CPU inference is slow (~80s+/call)
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds
        self._http = http_client
        self._owns_client = http_client is None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._http

    async def complete(self, *, system: str, prompt: str) -> str:
        """Return the model completion for a system + user prompt.

        Raises on transport / non-2xx errors (so an offline Ollama surfaces
        loudly) and on an unparseable response shape.
        """
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": self.temperature,
            "stream": False,
        }
        resp = await self._client().post(
            f"{self.base_url}/chat/completions", json=payload,
        )
        resp.raise_for_status()
        return _extract_message(resp.json())

    async def aclose(self) -> None:
        """Close the underlying HTTP client iff this object created it."""
        if self._http is not None and self._owns_client:
            await self._http.aclose()
            self._http = None
