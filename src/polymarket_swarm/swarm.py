"""The analyst swarm: a Bull and a Bear debate the market.

Two opposing LLM personas reason over the same `MarketContext`:

  - BULL argues the market UNDERprices YES (true P(YES) is higher).
  - BEAR argues the market OVERprices YES (true P(YES) is lower).

Debate structure (multi-round):
  1. Both personas receive the gathered intelligence + the market price.
  2. ROUND 1 (opening): each states an initial thesis -> `AnalystArgument`.
  3. ROUND 2+ (rebuttal): each is handed the opponent's PRIOR-round argument
     and pokes holes in it, refining its own estimate.

The default is two rounds (opening + one rebuttal). Each persona only ever
sees the opponent's *prior* round, so order within a round confers no
information edge. The per-round history is preserved on the transcript.

The persona "brains" sit behind the `LLMClient` protocol, so any
chat-completion backend can drive the debate and a fake can drive the
tests. The concrete Anthropic adapter is intentionally deferred; this
module owns prompt construction, history threading, and the DETERMINISTIC
parsing of model replies.
"""
from __future__ import annotations

import re
from typing import Protocol

from polymarket_swarm.models import (
    AnalystArgument,
    AnalystStance,
    DebateRound,
    DebateTranscript,
    MarketContext,
)

DEFAULT_ROUNDS = 2  # opening + one rebuttal

# The exact reply shape personas must emit, so `parse_argument` can read it
# deterministically. Embedded in every system prompt.
RESPONSE_FORMAT = (
    "Respond in EXACTLY this format and nothing else:\n"
    "PROBABILITY: <your P(YES) as a decimal in 0..1>\n"
    "CONFIDENCE: <your confidence in 0..1>\n"
    "THESIS: <one sentence>\n"
    "KEY_POINTS:\n"
    "- <point>\n"
    "- <point>\n"
    "SOURCES:\n"
    "- <url backing a point>\n"
)

_HEADERS = ("PROBABILITY", "CONFIDENCE", "THESIS", "KEY_POINTS", "SOURCES")
_NUMBER_RE = re.compile(r"[-+]?\d*\.?\d+")
_HEADER_RE = re.compile(r"^\s*([A-Z_]+)\s*:")


class LLMClient(Protocol):
    """A pluggable chat-completion backend (one persona's reasoning engine)."""

    async def complete(self, *, system: str, prompt: str) -> str:
        """Return the model completion for a system + user prompt."""
        ...


# -------------------- deterministic reply parsing --------------------


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _find_label(lines: list[str], label: str) -> int | None:
    pattern = re.compile(rf"^\s*{label}\s*:", re.IGNORECASE)
    for i, line in enumerate(lines):
        if pattern.match(line):
            return i
    return None


def _value_after_colon(line: str) -> str:
    return line.split(":", 1)[1].strip() if ":" in line else ""


def _is_header(line: str) -> bool:
    m = _HEADER_RE.match(line)
    return bool(m and m.group(1).upper() in _HEADERS)


def _extract_float(text: str, label: str, *, default: float) -> float:
    lines = text.splitlines()
    i = _find_label(lines, label)
    if i is None:
        return default
    m = _NUMBER_RE.search(_value_after_colon(lines[i]))
    if m is None:
        return default
    try:
        return float(m.group())
    except ValueError:
        return default


def _extract_line(text: str, label: str, *, default: str) -> str:
    lines = text.splitlines()
    i = _find_label(lines, label)
    if i is None:
        return default
    return _value_after_colon(lines[i]) or default


def _extract_bullets(text: str, label: str) -> tuple[str, ...]:
    """Bullet lines under `label`, stopping at the next known header.

    Blank lines are skipped; a non-bullet, non-blank, non-header line ends
    the section.
    """
    lines = text.splitlines()
    i = _find_label(lines, label)
    if i is None:
        return ()
    out: list[str] = []
    for line in lines[i + 1:]:
        stripped = line.strip()
        if not stripped:
            continue
        if _is_header(line):
            break
        if stripped.startswith("-"):
            out.append(stripped.lstrip("-").strip())
        else:
            break
    return tuple(out)


def parse_argument(text: str, *, stance: AnalystStance) -> AnalystArgument:
    """Parse a persona's structured reply into an `AnalystArgument`.

    Deterministic + tolerant: a missing PROBABILITY defaults to 0.5 (a
    neutral prior, never a false extreme), CONFIDENCE to 0.0, THESIS to "",
    and the bullet sections to empty. Probability/confidence are clamped to
    [0, 1].
    """
    return AnalystArgument(
        stance=stance,
        thesis=_extract_line(text, "THESIS", default=""),
        key_points=_extract_bullets(text, "KEY_POINTS"),
        estimated_probability=_clamp01(_extract_float(text, "PROBABILITY", default=0.5)),
        confidence=_clamp01(_extract_float(text, "CONFIDENCE", default=0.0)),
        cited_sources=_extract_bullets(text, "SOURCES"),
    )


# -------------------- the swarm --------------------


class AnalystSwarm:
    """Runs the multi-round Bull-vs-Bear debate for a single market.

    Parameters
    ----------
    llm:
        The completion backend driving both personas. Optional at
        construction; `debate` raises if it's still None when called.
    rounds:
        Total debate rounds (>=1). Round 1 is opening statements; rounds 2+
        are rebuttals. Default 2 = opening + one rebuttal.
    """

    def __init__(self, llm: LLMClient | None = None, *, rounds: int = DEFAULT_ROUNDS) -> None:
        if rounds < 1:
            raise ValueError(f"rounds must be >= 1, got {rounds}")
        self.llm = llm
        self.rounds = rounds

    async def debate(self, context: MarketContext) -> DebateTranscript:
        """Run the full debate and return the transcript.

        For each round, the Bull and Bear each argue; from round 2 on, each
        is handed the opponent's PRIOR-round argument to rebut. The final
        (latest) argument per side becomes the transcript's `bull`/`bear`;
        every round is preserved in `exchanges`.
        """
        if self.llm is None:
            raise RuntimeError("AnalystSwarm requires an LLMClient")
        exchanges: list[DebateRound] = []
        prev_bull: AnalystArgument | None = None
        prev_bear: AnalystArgument | None = None
        for number in range(1, self.rounds + 1):
            bull = await self._argue(
                AnalystStance.BULL, context,
                round_number=number, rebuttal_to=prev_bear,
            )
            bear = await self._argue(
                AnalystStance.BEAR, context,
                round_number=number, rebuttal_to=prev_bull,
            )
            exchanges.append(DebateRound(number=number, bull=bull, bear=bear))
            prev_bull, prev_bear = bull, bear
        final = exchanges[-1]
        return DebateTranscript(
            market_id=context.market.market_id,
            bull=final.bull,
            bear=final.bear,
            exchanges=tuple(exchanges),
        )

    async def _argue(
        self,
        stance: AnalystStance,
        context: MarketContext,
        *,
        round_number: int,
        rebuttal_to: AnalystArgument | None = None,
    ) -> AnalystArgument:
        """Produce one persona's argument for one round (LLM call + parse)."""
        if self.llm is None:
            raise RuntimeError("AnalystSwarm requires an LLMClient")
        reply = await self.llm.complete(
            system=self._system_prompt(stance),
            prompt=self._user_prompt(
                stance, context, round_number=round_number, rebuttal_to=rebuttal_to,
            ),
        )
        return parse_argument(reply, stance=stance)

    def _system_prompt(self, stance: AnalystStance) -> str:
        """Persona system prompt: mandate + the required output format."""
        if stance is AnalystStance.BULL:
            role = "BULL"
            mandate = (
                "argue the market UNDERprices YES - your P(YES) should be HIGHER "
                "than the market price"
            )
        else:
            role = "BEAR"
            mandate = (
                "argue the market OVERprices YES - your P(YES) should be LOWER "
                "than the market price"
            )
        return (
            f"You are the {role} analyst in an adversarial two-persona debate over "
            f"a binary prediction market. Your mandate: {mandate}. Reason only from "
            f"the provided intelligence and first principles, and cite the source "
            f"URLs you rely on. Be concrete and concise.\n\n" + RESPONSE_FORMAT
        )

    def _user_prompt(
        self,
        stance: AnalystStance,
        context: MarketContext,
        *,
        round_number: int,
        rebuttal_to: AnalystArgument | None = None,
    ) -> str:
        """User prompt: market + intelligence, plus the opponent's prior
        argument when rebutting (this is how debate history is threaded)."""
        market = context.market
        intel = context.intelligence
        lines = [
            f"MARKET: {market.question}",
            f"MARKET PRICE (implied P(YES)): {market.yes_price:.3f}",
            f"RESOLVES: {market.end_date_iso or 'unknown'}",
            "",
            "INTELLIGENCE:",
            intel.summary or "(no summary provided)",
        ]
        lines += [f"- {s.title}: {s.snippet} ({s.url})" for s in intel.sources]
        if rebuttal_to is None:
            lines += ["", f"ROUND {round_number} (opening): state your initial argument."]
        else:
            opponent = "BEAR" if stance is AnalystStance.BULL else "BULL"
            lines += [
                "",
                f"ROUND {round_number} (rebuttal). The {opponent} argued:",
                f"  PROBABILITY: {rebuttal_to.estimated_probability:.3f}",
                f"  THESIS: {rebuttal_to.thesis}",
            ]
            lines += [f"  - {point}" for point in rebuttal_to.key_points]
            lines += ["Poke logical holes in that argument, then refine your estimate."]
        lines += ["", "Respond in the required format."]
        return "\n".join(lines)
