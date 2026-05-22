"""Cross-platform arb scanner: Kalshi <-> Polymarket on identical-settlement markets.

Validate-first tool for the ONE structurally-sound edge found in this project: the
SAME real-world outcome priced differently on two venues is a NON-model arb (you don't
predict the outcome, you lock the price gap). Proven on the 2028 Dem-nominee market
(32/38 candidates showed a positive net executable spread), but that market locks
capital until ~2028 -> useless annualized. This scanner adds the metric that matters:
ANNUALIZED return = net_spread / capital / (days_to_resolution / 365). Short-dated
markets are the real target.

For a candidate-list market (e.g. a 2026 governor's race) it pulls every candidate
from BOTH venues, matches by name, and for each computes the executable locked arb
using real best bid/ask on both sides:
  - dir A: buy Kalshi YES @K_ask, buy PM NO  @(1-PM_bid)  -> profit = PM_bid - K_ask
  - dir B: buy PM YES  @PM_ask, buy Kalshi NO @(1-K_bid)  -> profit = K_bid - PM_ask
Net of the Kalshi taker fee (0.07*p*(1-p)); PM trading fee ~0 (noted, not guaranteed).
Outcome-independent: one leg pays $1 at resolution, the other $0.

This is OPTIMISTIC on size (top-of-book only; real depth may be far thinner) -- so a
positive result here is necessary, not sufficient. Confirm depth + settlement-rule
identity before any capital.

Run:
    uv run python scripts/arb_scan.py --kalshi-series KXGOVCA --pm-query "california governor 2026"
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone

import httpx

KAL = "https://api.elections.kalshi.com/trade-api/v2"
GAM = "https://gamma-api.polymarket.com"
_STOP = {"will", "win", "wins", "the", "be", "next", "2026", "2028", "governor",
         "senator", "senate", "election", "presidential", "primary", "race", "of",
         "democratic", "republican", "nomination", "nominee", "party", "for", "us"}


def asc(x: object) -> str:
    return str(x).encode("ascii", "replace").decode("ascii")


def key_name(s: str) -> str:
    """Normalize a person/outcome label to a match key (last meaningful token)."""
    toks = [t for t in re.sub(r"[^a-z ]", " ", asc(s).lower()).split()
            if len(t) > 2 and t not in _STOP]
    return toks[-1] if toks else ""


def f(x: object) -> float | None:
    try:
        return float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def kfee(p: float) -> float:
    return 0.07 * p * (1.0 - p)


def fetch_kalshi(cl: httpx.Client, series: str) -> tuple[dict[str, tuple], int | None]:
    out: dict[str, tuple] = {}
    close_ms = None
    for m in cl.get(f"{KAL}/markets", params={"series_ticker": series, "status": "open",
                                              "limit": 500}).json().get("markets", []):
        nm = m.get("yes_sub_title") or m.get("title") or ""
        kb, ka = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
        if kb is None and ka is None:
            continue
        out[key_name(nm)] = (asc(nm), kb, ka)
        cm = m.get("close_time")
        if cm:
            try:
                close_ms = int(datetime.fromisoformat(
                    str(cm).replace("Z", "+00:00")).timestamp() * 1000)
            except ValueError:
                pass
    return out, close_ms


def fetch_pm(cl: httpx.Client, query: str) -> tuple[dict[str, tuple], str | None, str | None]:
    words = [w for w in query.lower().split() if w]
    evs = cl.get(f"{GAM}/events", params={"closed": "false", "limit": 500,
                                          "order": "volume", "ascending": "false"}).json()
    ev = None
    for e in evs:
        t = asc(e.get("title", "")).lower()
        if all(w in t for w in words):
            ev = e
            break
    if ev is None:
        cand = [asc(e.get("title")) for e in evs
                if any(w in asc(e.get("title", "")).lower() for w in words)]
        print(f"  PM event not found for {query!r}. Closest titles: {cand[:8]}", file=sys.stderr)
        return {}, None, None
    out: dict[str, tuple] = {}
    for m in ev.get("markets", []):
        # Multi-outcome "winner" events put the candidate in groupItemTitle (question is
        # shared across all outcomes); nomination-style events put it in question.
        label = m.get("groupItemTitle") or m.get("question") or ""
        pb, pa = f(m.get("bestBid")), f(m.get("bestAsk"))
        if pb is None and pa is None:
            continue
        out[key_name(label)] = (asc(label), pb, pa)
    return out, asc(ev.get("title")), asc(ev.get("endDate"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Kalshi<->Polymarket arb scanner.")
    p.add_argument("--kalshi-series", required=True)
    p.add_argument("--pm-query", required=True, help="Words that must all appear in PM event title.")
    p.add_argument("--min-net", type=float, default=0.005, help="Min net $ spread to list.")
    args = p.parse_args(argv)

    with httpx.Client(timeout=30.0, headers={"User-Agent": "phantom-copy/arb"}) as cl:
        kal, close_ms = fetch_kalshi(cl, args.kalshi_series)
        pm, pm_title, pm_end = fetch_pm(cl, args.pm_query)
    if not kal or not pm:
        print(f"Missing data: Kalshi={len(kal)} PM={len(pm)}.")
        return 0
    # Horizon = when the outcome is DECIDED (prices converge -> you can unwind), i.e. the
    # EARLIER resolution date. Kalshi often sets a long post-event settlement buffer.
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    cands_ms = []
    if pm_end:
        try:
            cands_ms.append(datetime.fromisoformat(pm_end.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            pass
    if close_ms:
        cands_ms.append(close_ms)
    days = max(0.5, (min(cands_ms) - now_ms) / 86_400_000) if cands_ms else None
    matched = sorted(set(kal) & set(pm))
    hdr = (f"Kalshi {args.kalshi_series} ({len(kal)}) <-> PM '{pm_title}' ({len(pm)}); "
           f"matched {len(matched)}")
    print(hdr + (f"; days-to-resolution~{days:.0f}" if days else ""))

    hits = []
    for c in matched:
        _, kb, ka = kal[c]
        _, pb, pa = pm[c]
        if None in (kb, ka, pb, pa):
            continue
        a, b = pb - ka, kb - pa
        if a >= b:
            gross, kp, outlay = a, ka, ka + (1.0 - pb)
        else:
            gross, kp, outlay = b, kb, pa + (1.0 - kb)
        net = gross - kfee(kp)
        if net < args.min_net or outlay <= 0:
            continue
        ann = (net / outlay) / (days / 365.0) if days else None
        hits.append((net, ann, c, kb, ka, pb, pa))
    hits.sort(key=lambda h: -(h[1] if h[1] is not None else h[0]))
    print(f"\n  {'cand':12s} {'Kbid':>5s} {'Kask':>5s} {'PMbid':>5s} {'PMask':>5s} "
          f"{'net$':>6s} {'annualized':>11s}")
    for net, ann, c, kb, ka, pb, pa in hits:
        astr = f"{ann:+.1%}" if ann is not None else "n/a"
        print(f"  {c:12s} {kb:5.3f} {ka:5.3f} {pb:5.3f} {pa:5.3f} {net:+6.3f} {astr:>11s}")
    print(f"\n{len(hits)} candidates with net spread >= ${args.min_net:.3f} "
          f"(top-of-book only; confirm depth + settlement-rule identity before capital).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
