"""Cross-venue monitor: unified Kalshi + Polymarket view, manual or SHADOW-PIPELINE.

Not an auto-trader. This project proved (7 ways, zero live capital lost) that no
systematic retail edge exists on these venues, so this tool surfaces where the two
venues DISAGREE on identical-settlement markets and hands the decision to YOU.

Two modes:
  * one-shot (default): auto-discover overlapping events by candidate fingerprint,
    print divergences ranked as LEADS to judge.
  * --loop (shadow pipeline): every --interval seconds, scan; for each NEW lead above
    --min-gap, ask the local LLM (legal_guard) whether the two contracts truly settle
    identically (advisory basis-risk screen), and hand "clean" ones to the SHADOW
    router (auto_router) which LOGS the intended two-leg trade + a hypothetical-PnL
    ledger. It NEVER sends an order (LIVE_AUTOMATION_ENABLED=False, and there is no
    Polymarket executor). The shadow ledger is the honest, capital-free way to find
    out whether the edge is real in live conditions before anyone discusses arming.

AUTO-DISCOVERY: identical-settlement multi-candidate events are fingerprinted by their
outcome names; we match a Kalshi event to a Polymarket event by candidate-name overlap
AND title-token overlap (so "nominee" != "winner"). Guardrails: real-quote filter
(no empty 0/1 books), stale skip.

Run:
    uv run python scripts/cross_venue_monitor.py
    uv run python scripts/cross_venue_monitor.py --loop --interval 30
    uv run python scripts/cross_venue_monitor.py --loop --cycles 1 --no-guard   # plumbing test
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import UTC, datetime

import httpx

from phantom.execution.auto_router import DEFAULT_LEDGER, Divergence, ShadowRouter
from phantom.intelligence.legal_guard import BasisRiskAssessment, assess_basis_risk

KAL = "https://api.elections.kalshi.com/trade-api/v2"
GAM = "https://gamma-api.polymarket.com"
KAL_CATEGORIES = {"Politics", "Elections"}
_CAND_STOP = {"will", "win", "wins", "the", "be", "next", "2024", "2025", "2026", "2027",
              "2028", "governor", "senator", "senate", "election", "presidential", "primary",
              "race", "of", "democratic", "republican", "nomination", "nominee", "party",
              "for", "us", "winner", "who", "house", "control", "mayor", "mayoral"}
_TITLE_STOP = {"will", "the", "be", "next", "of", "for", "in", "by", "to", "who", "a", "an",
               "and", "at", "is"}


def asc(x: object) -> str:
    return str(x).encode("ascii", "replace").decode("ascii")


def key_name(s: str) -> str:
    toks = [t for t in re.sub(r"[^a-z ]", " ", asc(s).lower()).split()
            if len(t) > 2 and t not in _CAND_STOP]
    return toks[-1] if toks else ""


def title_tokens(s: str) -> set[str]:
    return {t for t in re.sub(r"[^a-z ]", " ", asc(s).lower()).split()
            if len(t) > 2 and t not in _TITLE_STOP}


def f(x: object) -> float | None:
    try:
        return float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def iso_ms(iso: object) -> float | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() * 1000
    except (ValueError, AttributeError):
        return None


def real_quote(b: float | None, a: float | None, max_spread: float) -> bool:
    return (b is not None and a is not None and b > 0.0 and a < 1.0
            and a >= b and (a - b) <= max_spread)


def mid(b: float | None, a: float | None) -> float | None:
    vals = [v for v in (b, a) if v is not None]
    return sum(vals) / len(vals) if vals else None


def ba(b: float | None, a: float | None) -> str:
    bs = f"{b:.2f}" if b is not None else " - "
    az = f"{a:.2f}" if a is not None else " - "
    return f"{bs}/{az}"


def fetch_kalshi_events(cl: httpx.Client, max_pages: int) -> list[dict]:
    """Open Kalshi multi-candidate events in target categories; cands carry rules text."""
    out: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        params: dict[str, object] = {"status": "open", "with_nested_markets": "true",
                                     "limit": 200}
        if cursor:
            params["cursor"] = cursor
        r = cl.get(f"{KAL}/events", params=params)
        if r.status_code == 429:
            time.sleep(1.5)
            continue
        data = r.json()
        for e in data.get("events", []):
            if e.get("category") not in KAL_CATEGORIES:
                continue
            cands: dict[str, tuple] = {}
            close_ms = None
            for m in e.get("markets", []):
                nm = m.get("yes_sub_title") or ""
                kb, ka = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
                if not nm or (kb is None and ka is None):
                    continue
                cands[key_name(nm)] = (asc(nm), kb, ka, asc(m.get("rules_primary") or ""))
                close_ms = iso_ms(m.get("close_time")) or close_ms
            if len(cands) >= 4:
                out.append({"title": asc(e.get("title")), "res_ms": close_ms, "cands": cands})
        cursor = data.get("cursor")
        if not cursor or not data.get("events"):
            break
        time.sleep(0.2)
    return out


def fetch_pm_events(cl: httpx.Client, limit: int = 500) -> list[dict]:
    evs = cl.get(f"{GAM}/events", params={"closed": "false", "limit": limit,
                                          "order": "volume", "ascending": "false"}).json()
    out: list[dict] = []
    for e in evs:
        cands: dict[str, tuple] = {}
        for m in e.get("markets", []):
            label = m.get("groupItemTitle") or m.get("question") or ""
            pb, pa = f(m.get("bestBid")), f(m.get("bestAsk"))
            if not label or (pb is None and pa is None):
                continue
            cands[key_name(label)] = (asc(label), pb, pa, asc(m.get("description") or ""))
        if len(cands) >= 4:
            out.append({"title": asc(e.get("title")), "res_ms": iso_ms(e.get("endDate")),
                        "cands": cands})
    return out


def auto_pairs(kal_events: list[dict], pm_events: list[dict],
               min_overlap: int, min_title: int) -> list[tuple]:
    pairs = []
    for pe in pm_events:
        pk, ptt = set(pe["cands"]), title_tokens(pe["title"])
        best, best_score = None, (0, 0)
        for ke in kal_events:
            ov = len(pk & set(ke["cands"]))
            if ov < min_overlap:
                continue
            tov = len(ptt & title_tokens(ke["title"]))
            if (tov, ov) > best_score:
                best, best_score = ke, (tov, ov)
        if best and best_score[0] >= min_title:
            res = [x for x in (best["res_ms"], pe["res_ms"]) if x]
            pairs.append((pe["title"], min(res) if res else None,
                          best["cands"], pe["cands"], best_score[1]))
    return pairs


def _collect_leads(pairs: list[tuple], min_gap: float, max_spread: float) -> list[tuple]:
    """Real-quote, non-stale divergences >= min_gap, newest-first by gap size."""
    now = datetime.now(UTC).timestamp() * 1000
    leads = []
    for label, res_ms, kal, pm, _ov in pairs:
        days = (res_ms - now) / 86_400_000 if res_ms else None
        if days is not None and days < -1:
            continue
        for k in set(kal) & set(pm):
            knm, kb, ka, krules = kal[k]
            _, pb, pa, prules = pm[k]
            km, pmid = mid(kb, ka), mid(pb, pa)
            if km is None or pmid is None or not real_quote(kb, ka, max_spread) \
                    or not real_quote(pb, pa, max_spread):
                continue
            gap = km - pmid
            if abs(gap) >= min_gap:
                leads.append((abs(gap), label, knm, kb, ka, pb, pa, days, krules, prules))
    leads.sort(reverse=True, key=lambda x: x[0])
    return leads


def analyze(pairs: list[tuple], min_gap: float, top: int, max_spread: float) -> None:
    leads = _collect_leads(pairs, min_gap, max_spread)
    print("\n===== CROSS-VENUE DIVERGENCES (real two-sided quotes; leads to JUDGE) =====")
    print(f"  {'event':30s} {'outcome':14s} {'Kalshi':>7s} {'PM':>7s} {'gap':>7s} {'resolves':>9s}")
    for _ag, label, knm, kb, ka, pb, pa, days, _kr, _pr in leads[:15]:
        km, pmid = mid(kb, ka), mid(pb, pa)
        dstr = f"~{days:.0f}d" if days is not None else "?"
        print(f"  {label[:30]:30s} {knm[:14]:14s} {km:7.3f} {pmid:7.3f} "
              f"{km - pmid:+7.3f} {dstr:>9s}")
    if not leads:
        print("  (none -- venues agree where they overlap with real quotes)")
    print("\nEach divergence is a LEAD. Before acting: same settlement criteria? real "
          "depth? stale? Your judgment decides.")


def run_cycle(args: argparse.Namespace, router: ShadowRouter,
              assessed_events: dict[str, BasisRiskAssessment],
              seen_leads: set[tuple], cycle: int) -> None:
    with httpx.Client(timeout=30.0, headers={"User-Agent": "phantom-copy/monitor"}) as cl:
        kal_events = fetch_kalshi_events(cl, args.kalshi_pages)
        pm_events = fetch_pm_events(cl)
    pairs = auto_pairs(kal_events, pm_events, args.min_overlap, args.min_title_overlap)
    leads = _collect_leads(pairs, args.min_gap, args.max_spread)
    n_assess = n_new = 0
    for _ag, label, knm, kb, ka, pb, pa, days, krules, prules in leads:
        leadid = (label, knm)
        if leadid in seen_leads:
            continue
        # Basis risk is an EVENT property (every outcome shares the settlement criteria),
        # so assess it ONCE per event -- consistent verdicts AND far fewer LLM calls.
        if label not in assessed_events:
            if not args.guard:  # plumbing test only -- bypasses the advisory screen
                assessed_events[label] = BasisRiskAssessment(
                    False, 1.0, "guard disabled (plumbing test)", ok=True)
            elif n_assess < args.max_assess:
                assessed_events[label] = assess_basis_risk(
                    krules or f"{label}: {knm}", prules or f"{label}: {knm}",
                    model=args.model)
                n_assess += 1
            else:
                continue  # event not yet assessed and per-cycle LLM budget spent
        a = assessed_events[label]
        seen_leads.add(leadid)
        n_new += 1
        router.evaluate(Divergence(label, knm, kb, ka, pb, pa, days,
                                   a.basis_risk, a.confidence, a.ok))
    print(f"[cycle {cycle}] pairs={len(pairs)} leads={len(leads)} new={n_new} "
          f"llm_calls={n_assess} | shadow_trades={router.n_trades} "
          f"hypothetical_pnl=${router.cum_pnl:+.3f} (UPPER BOUND -> {router.ledger_path})")


async def run_loop(args: argparse.Namespace) -> None:
    router = ShadowRouter(max_capital_usd=args.max_capital, min_net_edge=args.min_net_edge,
                          min_confidence=args.min_confidence)
    assessed_events: dict[str, BasisRiskAssessment] = {}
    seen_leads: set[tuple] = set()
    print(f"SHADOW pipeline: interval={args.interval}s guard={args.guard} "
          f"model={args.model} | LOG-ONLY, never fires.", file=sys.stderr)
    cycle = 0
    while True:
        cycle += 1
        await asyncio.to_thread(run_cycle, args, router, assessed_events, seen_leads, cycle)
        if args.cycles and cycle >= args.cycles:
            break
        await asyncio.sleep(args.interval)


def report_ledger(path) -> int:
    """Summarize the shadow ledger: would-be trades + hypothetical (upper-bound) PnL."""
    if not path.is_file():
        print(f"No shadow ledger at {path}. Run `--loop` first to populate it.")
        return 0
    trades = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()
              if ln.strip()]
    if not trades:
        print(f"Shadow ledger {path} is empty.")
        return 0
    total = sum(t["hypothetical_pnl"] for t in trades)
    cap = sum(t["capital_usd"] for t in trades) or 1.0
    by_event: dict[str, list] = {}
    for t in trades:
        rec = by_event.setdefault(t["event"], [0, 0.0])
        rec[0] += 1
        rec[1] += t["hypothetical_pnl"]
    print(f"SHADOW LEDGER {path}  --  {len(trades)} would-be trades")
    print(f"  hypothetical PnL (UPPER BOUND): ${total:+.2f} on ${cap:.2f} deployed "
          f"({total / cap:+.1%}); ignores depth/leg-risk/slippage -> real is worse.")
    print(f"  {'event':40s} {'n':>3s} {'hyp_pnl':>9s}")
    for ev, (n, pnl) in sorted(by_event.items(), key=lambda kv: -kv[1][1]):
        print(f"  {ev[:40]:40s} {n:3d} {pnl:+9.3f}")
    print("\nThese are NOT real fills. The honest test: does this stay positive after real "
          "depth, fees, and actual settlement? Run --loop for days and watch.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Auto-discovering Kalshi<->Polymarket monitor.")
    p.add_argument("--min-gap", type=float, default=0.02)
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--min-overlap", type=int, default=4)
    p.add_argument("--min-title-overlap", type=int, default=2)
    p.add_argument("--max-spread", type=float, default=0.20)
    p.add_argument("--kalshi-pages", type=int, default=15)
    # shadow-pipeline flags
    p.add_argument("--loop", action="store_true", help="Run the continuous shadow pipeline.")
    p.add_argument("--interval", type=float, default=30.0, help="Seconds between cycles.")
    p.add_argument("--cycles", type=int, default=0, help="Stop after N cycles (0 = forever).")
    p.add_argument("--no-guard", dest="guard", action="store_false",
                   help="Bypass the LLM basis-risk screen (plumbing test only).")
    p.add_argument("--max-assess", type=int, default=3, help="Max LLM calls per cycle.")
    p.add_argument("--model", default="llama3.1:latest",
                   help="Ollama model for the basis-risk screen (qwen2.5:32b too slow on CPU).")
    p.add_argument("--max-capital", type=float, default=10.0, help="Shadow $ per trade.")
    p.add_argument("--min-net-edge", type=float, default=0.01)
    p.add_argument("--min-confidence", type=float, default=0.70)
    p.add_argument("--report", action="store_true",
                   help="Summarize the shadow ledger (data/live/shadow_ledger.jsonl) and exit.")
    args = p.parse_args(argv)

    if args.report:
        return report_ledger(DEFAULT_LEDGER)
    if args.loop:
        asyncio.run(run_loop(args))
        return 0
    with httpx.Client(timeout=30.0, headers={"User-Agent": "phantom-copy/monitor"}) as cl:
        print("Auto-discovering overlapping Kalshi<->Polymarket events...", file=sys.stderr)
        kal_events = fetch_kalshi_events(cl, args.kalshi_pages)
        pm_events = fetch_pm_events(cl)
    pairs = auto_pairs(kal_events, pm_events, args.min_overlap, args.min_title_overlap)
    print(f"Scanned {len(kal_events)} Kalshi + {len(pm_events)} PM events; "
          f"auto-matched {len(pairs)} identical-settlement pairs.")
    if pairs:
        analyze(pairs, args.min_gap, args.top, args.max_spread)
    return 0


if __name__ == "__main__":
    sys.exit(main())
