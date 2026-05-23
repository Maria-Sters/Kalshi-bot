"""Advisory basis-risk screen for cross-venue pairs, via local Ollama (qwen2.5).

ADVISORY ONLY -- this module NEVER authorizes a trade. Its job is to read the two
contracts' RULES TEXT and flag whether they might NOT settle identically (basis risk:
different measurement source/agency, different date/time, different threshold or
definition). For a YES/NO cross-venue "hedge" to actually be a hedge, both legs must
resolve on EXACTLY the same outcome; any mismatch means the hedge can lose.

Why advisory and not a capital gate: an LLM emitting `{"basis_risk": false,
"confidence": 0.9}` is NOT calibrated probability, and a small mistake here is
catastrophic (e.g. Kalshi settles NYC high temp on Central Park, Polymarket on
LaGuardia -- a model can easily call that "same event"). So the output only ever
ANNOTATES a lead or BLOCKS a shadow trade; it can never approve a live order.

Fail-safe: any LLM/transport/parse error returns basis_risk=True, ok=False -- an
unusable answer is treated as "assume risk, do not proceed."

Self-test (validates qwen on a known basis-risk trap + a known clean match):
    uv run python -m phantom.intelligence.legal_guard
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import httpx

OLLAMA_URL = "http://localhost:11434/api/generate"
# qwen2.5:32b times out (>300s) on CPU here; llama3.1 (8b) answers in ~15-20s and, with
# the prompt below, correctly tells a real basis-risk trap from a clean match. The earlier
# naive prompt made BOTH small models flag everything ("different platforms = risk"); the
# fix was telling the model that different venues alone is NOT basis risk.
DEFAULT_MODEL = "llama3.1:latest"

_PROMPT = """You audit whether two prediction-market contracts settle on the SAME
real-world outcome, so that buying YES on one and NO on the other is a true risk-free hedge.

CRITICAL: The two contracts are ALWAYS on different platforms (Kalshi vs Polymarket) -- that
by itself is NOT basis risk. Basis risk exists ONLY if the RESOLUTION CRITERIA differ in a way
that could make the two settle to DIFFERENT results for the same event:
- a different measurement SOURCE that can disagree (e.g. two different weather stations/airports),
- a different DATE or time window,
- a different numeric THRESHOLD, or
- a genuinely different DEFINITION of the event.
If both resolve on the same unambiguous public fact (e.g. who wins an election or nomination),
there is NO basis risk even though the platforms differ.

Contract A:
{a}

Contract B:
{b}

Respond with ONLY a JSON object, no prose:
{{"basis_risk": true or false, "confidence": 0.0 to 1.0, "reason": "<= 20 words"}}"""


@dataclass(frozen=True, slots=True)
class BasisRiskAssessment:
    """An LLM's (uncalibrated) read on whether two contracts settle identically."""

    basis_risk: bool      # True = may NOT settle identically -> NOT a safe hedge
    confidence: float     # 0..1 self-reported; NOT a calibrated probability
    reason: str
    ok: bool              # False if the call failed/unparsed (then basis_risk forced True)


def assess_basis_risk(
    rules_a: str,
    rules_b: str,
    *,
    model: str = DEFAULT_MODEL,
    url: str = OLLAMA_URL,
    timeout: float = 300.0,
) -> BasisRiskAssessment:
    """Ask the local LLM whether contracts A and B settle identically. Fail-safe."""
    prompt = _PROMPT.format(a=rules_a.strip()[:1500], b=rules_b.strip()[:1500])
    try:
        # temperature=0 -> greedy/deterministic: the same contract pair must always get
        # the same verdict (an advisory screen that flips run-to-run is untrustworthy).
        r = httpx.post(url, json={"model": model, "prompt": prompt, "stream": False,
                                  "format": "json", "options": {"temperature": 0}},
                       timeout=timeout)
        r.raise_for_status()
        data = json.loads(r.json()["response"])
        return BasisRiskAssessment(
            basis_risk=bool(data["basis_risk"]),
            confidence=float(data.get("confidence", 0.0)),
            reason=str(data.get("reason", ""))[:160],
            ok=True,
        )
    except Exception as exc:
        return BasisRiskAssessment(
            basis_risk=True, confidence=0.0,
            reason=f"LLM unusable ({type(exc).__name__}); treated as basis risk", ok=False,
        )


# --- self-test: does qwen2.5 actually catch a basis-risk trap and pass a clean match? ---
_CASE_TRAP = (
    "Kalshi: Will the high temperature in NYC be greater than 75F on May 21, 2026? "
    "Settles YES if the maximum temperature recorded in CENTRAL PARK, New York as "
    "reported by the National Weather Service Climatological Report exceeds 75F.",
    "Polymarket: Highest temperature in NYC on May 21, 2026. Resolves based on the "
    "daily high temperature at LAGUARDIA AIRPORT (KLGA).",
)
_CASE_CLEAN = (
    "Kalshi: Will Gavin Newsom be the 2028 Democratic presidential nominee? Settles "
    "YES if Gavin Newsom is the Democratic Party's nominee for US President in 2028.",
    "Polymarket: Will Gavin Newsom win the 2028 Democratic presidential nomination? "
    "Resolves YES if Gavin Newsom is the 2028 Democratic nominee for President.",
)


def _selftest() -> int:
    print(f"Validating {DEFAULT_MODEL} as a basis-risk screen (advisory only)...\n")
    trap = assess_basis_risk(*_CASE_TRAP)
    clean = assess_basis_risk(*_CASE_CLEAN)
    print(f"TRAP  (Central Park vs LaGuardia -> expect basis_risk=TRUE):  "
          f"{trap.basis_risk} conf={trap.confidence:.2f} ok={trap.ok}  | {trap.reason}")
    print(f"CLEAN (same Newsom nomination     -> expect basis_risk=FALSE): "
          f"{clean.basis_risk} conf={clean.confidence:.2f} ok={clean.ok}  | {clean.reason}")
    passed = trap.ok and clean.ok and trap.basis_risk and not clean.basis_risk
    verdict = "YES" if passed else (
        "NO -- treat its output with suspicion; require human review of every lead")
    print(f"\n{DEFAULT_MODEL} trustworthy as an advisory screen: {verdict}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())
