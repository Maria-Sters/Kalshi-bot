"""Cross-venue monitor with AUTO-DISCOVERY: unified Kalshi + Polymarket view for judgment.

Not an auto-trader. This project proved (7 ways, zero live capital lost) that no systematic
retail edge exists on these venues, so this tool does the honest opposite of pretending
otherwise: it surfaces where the two venues DISAGREE on identical-settlement markets and
hands the decision to YOU. A divergence is a LEAD to judge (real mispricing? basis risk?
stale/thin quote?), never an auto-trade.

AUTO-DISCOVERY (the free alternative to paid "entity resolution"): identical-settlement
multi-candidate events are FINGERPRINTED by their outcome names. We pull both venues' full
event lists (with nested bid/ask) in bulk and match a Kalshi event to a Polymarket event by:
  1. candidate-name OVERLAP (>= --min-overlap shared last names), AND
  2. title-token overlap (>= --min-title-overlap shared role/office words) -- so we don't
     confuse "Democratic NOMINEE" with "Presidential WINNER" (same people, different bet).

Three trust guardrails learned from real output:
  - real-quote filter: a leg counts only if bid>0, ask<1, spread<=--max-spread (kills the
    0.00/1.00 empty-book quotes that fake a 50c "price").
  - title disambiguation (above): stops same-people-different-question false matches.
  - stale skip: drop pairs already past resolution.

Run:
    uv run python scripts/cross_venue_monitor.py
    uv run python scripts/cross_venue_monitor.py --min-gap 0.03 --kalshi-pages 20
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime, timezone

import httpx

KAL = "https://api.elections.kalshi.com/trade-api/v2"
GAM = "https://gamma-api.polymarket.com"
KAL_CATEGORIES = {"Politics", "Elections"}
# Stripped when extracting a candidate's match key (we want the person's surname).
_CAND_STOP = {"will", "win", "wins", "the", "be", "next", "2024", "2025", "2026", "2027",
              "2028", "governor", "senator", "senate", "election", "presidential", "primary",
              "race", "of", "democratic", "republican", "nomination", "nominee", "party",
              "for", "us", "winner", "who", "house", "control", "mayor", "mayoral"}
# Stripped when extracting title tokens; ROLE words (nominee/winner/president/...) are KEPT
# on purpose -- they are exactly what distinguishes one bet from another on the same people.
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
    """A genuine two-sided market (not an empty 0/1 book or an illiquid wide spread)."""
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
                cands[key_name(nm)] = (asc(nm), kb, ka)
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
            cands[key_name(label)] = (asc(label), pb, pa)
        if len(cands) >= 4:
            out.append({"title": asc(e.get("title")), "res_ms": iso_ms(e.get("endDate")),
                        "cands": cands})
    return out


def auto_pairs(kal_events: list[dict], pm_events: list[dict],
               min_overlap: int, min_title: int) -> list[tuple]:
    """Match by candidate overlap, then pick the Kalshi event whose TITLE best matches
    (so 'nominee' pairs with 'nominee', not 'winner'). Self-validating, no paid API."""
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


def analyze(pairs: list[tuple], min_gap: float, top: int, max_spread: float) -> None:
    now = datetime.now(timezone.utc).timestamp() * 1000
    leads: list[tuple] = []
    pairs.sort(key=lambda p: (p[1] is None, p[1] or 0))
    for label, res_ms, kal, pm, ov in pairs:
        days = (res_ms - now) / 86_400_000 if res_ms else None
        if days is not None and days < -1:
            continue  # already resolved / stale
        rows = []
        for k in set(kal) & set(pm):
            knm, kb, ka = kal[k]
            _, pb, pa = pm[k]
            km, pmid = mid(kb, ka), mid(pb, pa)
            if km is None or pmid is None:
                continue
            gap = km - pmid
            ok = real_quote(kb, ka, max_spread) and real_quote(pb, pa, max_spread)
            rows.append((gap, knm, kb, ka, pb, pa, ok))
            if ok:
                leads.append((abs(gap), gap, label, knm, km, pmid, days))
        if not rows:
            continue
        rows.sort(key=lambda r: (not r[6], -abs(r[0])))  # real quotes first, then by gap
        dstr = f"~{days:.0f}d" if days is not None else "?"
        print(f"\n=== {label[:48]}  | resolves {dstr} | {len(rows)} shared (overlap {ov}) ===")
        for gap, knm, kb, ka, pb, pa, ok in rows[:top]:
            flag = ("  <--" if abs(gap) >= min_gap else "") if ok else "  (thin/empty)"
            print(f"  {knm[:16]:16s} K {ba(kb, ka):>11s}  PM {ba(pb, pa):>11s}  "
                  f"gap {gap:+.3f}{flag}")

    leads.sort(reverse=True)
    print("\n===== BIGGEST CROSS-VENUE DIVERGENCES (real two-sided quotes; leads to JUDGE) =====")
    print(f"  {'event':30s} {'outcome':14s} {'Kalshi':>7s} {'PM':>7s} {'gap':>7s} {'resolves':>9s}")
    shown = 0
    for ad, gap, label, knm, km, pmid, days in leads:
        if ad < min_gap or shown >= 15:
            break
        dstr = f"~{days:.0f}d" if days is not None else "?"
        print(f"  {label[:30]:30s} {knm[:14]:14s} {km:7.3f} {pmid:7.3f} {gap:+7.3f} {dstr:>9s}")
        shown += 1
    if not shown:
        print("  (none above threshold -- venues agree where they overlap with real quotes)")
    print("\nEach divergence is a LEAD. Before acting: (1) do both venues settle on the SAME "
          "criteria? (2) real depth behind the quote? (3) stale? Your judgment decides.")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Auto-discovering Kalshi<->Polymarket monitor.")
    p.add_argument("--min-gap", type=float, default=0.02)
    p.add_argument("--top", type=int, default=6)
    p.add_argument("--min-overlap", type=int, default=4,
                   help="Shared candidate names to confirm a Kalshi<->PM match.")
    p.add_argument("--min-title-overlap", type=int, default=2,
                   help="Shared title words required (disambiguates nominee vs winner etc.).")
    p.add_argument("--max-spread", type=float, default=0.20,
                   help="Max bid-ask spread for a quote to count as a real market.")
    p.add_argument("--kalshi-pages", type=int, default=15)
    args = p.parse_args(argv)

    with httpx.Client(timeout=30.0, headers={"User-Agent": "phantom-copy/monitor"}) as cl:
        print("Auto-discovering overlapping Kalshi<->Polymarket events...", file=sys.stderr)
        kal_events = fetch_kalshi_events(cl, args.kalshi_pages)
        pm_events = fetch_pm_events(cl)
    pairs = auto_pairs(kal_events, pm_events, args.min_overlap, args.min_title_overlap)
    print(f"Scanned {len(kal_events)} Kalshi + {len(pm_events)} PM multi-candidate events; "
          f"auto-matched {len(pairs)} identical-settlement pairs.")
    if not pairs:
        print("No overlaps. Try --kalshi-pages 25, --min-overlap 3, or --min-title-overlap 1.")
        return 0
    analyze(pairs, args.min_gap, args.top, args.max_spread)
    return 0


if __name__ == "__main__":
    sys.exit(main())
