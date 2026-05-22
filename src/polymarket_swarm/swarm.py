"""The analyst swarm: a Bull and a Bear debate the market.

Instantiates two opposing LLM personas and runs them against the same
`MarketContext`:

  - BULL argues the market UNDERprices YES (true P(YES) is higher).
  - BEAR argues the market OVERprices YES (true P(YES) is lower).

Each persona reads the gathered intelligence, makes its case, and emits an
`AnalystArgument` (thesis + key points + its own P(YES) + confidence). The
pair becomes a `DebateTranscript` for the risk manager to adjudicate.

The persona "brains" are abstracted behind the `LLMClient` protocol so any
chat-completion backend (Claude, GPT, local) can drive the debate and be
mocked in tests.

SCAFFOLD ONLY (Sprint 6): `debate` and the per-persona call raise
`NotImplementedError`; no LLM is invoked.
"""
from __future__ import annotations

from typing import Protocol

from polymarket_swarm.models import (
    AnalystArgument,
    AnalystStance,
    DebateTranscript,
    MarketContext,
)


class LLMClient(Protocol):
    """A pluggable chat-completion backend (one persona's reasoning engine)."""

    async def complete(self, *, system: str, prompt: str) -> str:
        """Return the model completion for a system + user prompt."""
        ...


class AnalystSwarm:
    """Runs the Bull-vs-Bear debate for a single market.

    Parameters
    ----------
    llm:
        The completion backend driving both personas. Optional in the
        scaffold so the object can be wired without a live key.
    rounds:
        Debate rounds. Round 1 is opening statements; later rounds let each
        persona rebut the other's prior argument. The skeleton records the
        final argument per side.
    """

    def __init__(self, llm: LLMClient | None = None, *, rounds: int = 1) -> None:
        self.llm = llm
        self.rounds = rounds

    async def debate(self, context: MarketContext) -> DebateTranscript:
        """Run the full debate and return the transcript.

        Orchestration (once implemented): for each round, prompt the Bull
        and the Bear with the context (and, after round 1, the opponent's
        last argument), collecting an `AnalystArgument` from each. Returns
        a `DebateTranscript` carrying the final Bull and Bear arguments.
        """
        raise NotImplementedError("Sprint 6 scaffold: debate loop not wired yet")

    async def _argue(
        self,
        stance: AnalystStance,
        context: MarketContext,
        *,
        rebuttal_to: AnalystArgument | None = None,
    ) -> AnalystArgument:
        """Produce one persona's argument for one round.

        Builds the persona system prompt + a user prompt from the context
        (and an optional opponent argument to rebut), calls the LLM, and
        parses the reply into a structured `AnalystArgument`.
        """
        raise NotImplementedError("Sprint 6 scaffold: persona call not wired yet")

    def _system_prompt(self, stance: AnalystStance) -> str:
        """Return the persona system prompt for `stance`.

        Encodes the persona's mandate (Bull = build the strongest case that
        YES is underpriced; Bear = the opposite) and the required structured
        output (thesis, key points, P(YES), confidence, cited sources).
        """
        raise NotImplementedError("Sprint 6 scaffold: prompts not authored yet")
