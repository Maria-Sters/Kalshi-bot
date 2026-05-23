"""News-Speed Discretionary Cockpit -- surface breaking news next to UNREACTED Kalshi
contracts, for MANUAL review. NOT an auto-trader; nothing here places an order.

Each poll:
  1. Pull a free, keyless news feed (Google News RSS) for politics / crypto / economics.
  2. For each NEW headline, a fast local LLM (llama3.1, temp=0; qwen2.5:32b is too slow)
     decides if it's market-moving + extracts the key entity + a rough directional read.
  3. Match the entity to an open Kalshi contract (reuses cross_venue_monitor's universe).
  4. If that contract's price hasn't moved since the last market refresh (looks UNREACTED),
     fire a high-visibility terminal alert (with a bell) -- headline, price, the LLM's
     read, and a suggested side -- for YOU to judge and trade manually.

HONESTY (this matters): this project proved we have NO model that beats these markets.
So 'rough_prob' and 'edge' below are the LLM's GUESS, labelled UNVALIDATED -- a prompt for
your judgment, never a signal to trust blindly. This also will not beat machines to fast
repricings; it targets the slower end of the documented 2-15min window, surfaced to a human.

Run:
    uv run python scripts/news_streamer.py --interval 60
    uv run python scripts/news_streamer.py --cycles 1 --no-llm     # fast plumbing test
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime

import cross_venue_monitor as cvm
import httpx

OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "llama3.1:latest"

# sector -> (Google News search query, keyword set for the deterministic fallback tag)
SECTORS: dict[str, tuple[str, set[str]]] = {
    "Politics": ("US election OR president OR senate OR congress OR nominee OR primary",
                 {"election", "president", "senate", "congress", "nominee", "primary",
                  "governor", "impeach", "indict", "poll", "campaign", "trump"}),
    "Crypto": ("bitcoin OR ethereum OR crypto OR SEC crypto OR stablecoin",
               {"bitcoin", "btc", "ethereum", "eth", "crypto", "sec", "etf", "coinbase",
                "binance", "stablecoin", "ripple", "xrp", "solana"}),
    "Economics": ("federal reserve OR inflation OR jobs report OR interest rate OR CPI",
                  {"fed", "federal reserve", "inflation", "cpi", "jobs", "payroll",
                   "unemployment", "rate cut", "rate hike", "gdp", "powell", "recession"}),
}


def _ollama_json(prompt: str, model: str, timeout: float = 60.0) -> dict | None:
    try:
        r = httpx.post(OLLAMA_URL, json={"model": model, "prompt": prompt, "stream": False,
                                         "format": "json", "options": {"temperature": 0}},
                       timeout=timeout)
        r.raise_for_status()
        return json.loads(r.json()["response"])
    except Exception:
        return None


def fetch_news(cl: httpx.Client, query: str, limit: int = 12) -> list[tuple[str, str, str]]:
    try:
        r = cl.get("https://news.google.com/rss/search",
                   params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
        root = ET.fromstring(r.text)
    except (httpx.HTTPError, ET.ParseError):
        return []
    out = []
    for it in root.iter("item"):
        title = cvm.asc(it.findtext("title") or "")
        link = it.findtext("link") or ""
        src_el = it.find("source")
        src = cvm.asc(src_el.text) if src_el is not None and src_el.text else ""
        if title and link:
            out.append((title, link, src))
        if len(out) >= limit:
            break
    return out


def tag_headline(headline: str, model: str) -> dict | None:
    prompt = (
        "A breaking news headline just appeared. Could it move a Kalshi prediction market "
        "(US politics, crypto, or economics)? Extract the key tradeable entity and a rough "
        f'directional read.\n\nHeadline: "{headline}"\n\n'
        'Respond ONLY with JSON: {"market_moving": true or false, "sector": '
        '"Politics"|"Crypto"|"Economics"|"none", "entity": "<person/asset/event a contract '
        'would be about, e.g. Trump, Bitcoin, Fed rate cut>", "direction": "up"|"down"|'
        '"unclear", "prob": 0.0-1.0, "why": "<=15 words"}. prob = your ROUGH guess of the '
        "YES probability for the most relevant contract about that entity after this news "
        "(a guess, not a model)."
    )
    return _ollama_json(prompt, model)


def keyword_tag(headline: str) -> tuple[str, str] | None:
    low = headline.lower()
    for sector, (_q, kws) in SECTORS.items():
        for kw in kws:
            if kw in low:
                return sector, kw
    return None


def build_market_index(cl: httpx.Client, pages: int) -> dict[str, tuple]:
    """key_name(candidate) -> (event_title, name, bid, ask) over the open Kalshi universe."""
    idx: dict[str, tuple] = {}
    for ev in cvm.fetch_kalshi_events(cl, pages):
        for key, (name, kb, ka, _rules) in ev["cands"].items():
            if key:  # skip outcomes whose name reduces to an empty match key
                idx[key] = (ev["title"], name, kb, ka)
    return idx


def fire_alert(sector: str, headline: str, src: str, tag: dict | None,
               match: tuple | None, delta: float | None) -> None:
    mid_now = cvm.mid(match[2], match[3]) if match else None
    sys.stdout.write("\a")  # terminal bell
    print("\n" + "=" * 70)
    print(f"  >>> NEWS-SPEED ALERT  [{sector}]  {datetime.now(UTC):%H:%M:%S}Z")
    print(f"  HEADLINE : {headline[:62]}")
    print(f"  SOURCE   : {src}")
    if match:
        ev, name, kb, ka = match
        unreacted = "   [looks UNREACTED]" if (delta is not None and abs(delta) < 0.02) else ""
        dstr = f"  (delta since last refresh: {delta:+.3f})" if delta is not None else ""
        print(f"  MARKET   : {ev[:44]} -- {name}")
        print(f"  KALSHI   : YES {cvm.ba(kb, ka)}{dstr}{unreacted}")
    else:
        print(f"  MARKET   : no precise contract matched -- eyeball Kalshi {sector} markets")
    if tag:
        prob = tag.get("prob")
        print(f"  LLM READ : direction={tag.get('direction')} rough_prob={prob} "
              f"(UNVALIDATED guess) -- {str(tag.get('why', ''))[:40]}")
        if isinstance(prob, (int, float)) and mid_now is not None:
            edge = prob - mid_now
            side = "BUY_YES" if edge > 0 else "BUY_NO"
            print(f"  ROUGH GAP: {edge:+.2f} vs price {mid_now:.2f} -> consider {side} "
                  f"(LLM ESTIMATE ONLY -- not a validated model)")
    print("  ACTION   : REVIEW & DECIDE MANUALLY. Nothing is traded automatically.")
    print("=" * 70, flush=True)


class Cockpit:
    def __init__(self, pages: int) -> None:
        self.pages = pages
        self.seen: set[str] = set()
        self.idx: dict[str, tuple] = {}
        self.last_mid: dict[str, float] = {}
        self.delta_map: dict[str, float] = {}
        self.alerts = 0

    def refresh_markets(self, cl: httpx.Client) -> None:
        self.idx = build_market_index(cl, self.pages)
        self.delta_map = {}
        for key, (_ev, _nm, kb, ka) in self.idx.items():
            m = cvm.mid(kb, ka)
            if m is None:
                continue
            if key in self.last_mid:
                self.delta_map[key] = m - self.last_mid[key]
            self.last_mid[key] = m

    def cycle(self, cl: httpx.Client, args: argparse.Namespace) -> int:
        n = n_llm = 0
        for sector, (query, _kws) in SECTORS.items():
            for title, link, src in fetch_news(cl, query):
                if link in self.seen:
                    continue
                if args.llm:
                    if n_llm >= args.max_llm:
                        continue  # LLM budget spent this cycle; leave unseen, retry next
                    self.seen.add(link)
                    tag = tag_headline(title, args.model)
                    n_llm += 1
                    if not tag or not tag.get("market_moving"):
                        continue
                    sec, entity = tag.get("sector") or sector, str(tag.get("entity", ""))
                else:
                    self.seen.add(link)
                    kt = keyword_tag(title)
                    if not kt:
                        continue
                    sec, entity, tag = kt[0], kt[1], None
                key = cvm.key_name(entity)
                match = self.idx.get(key) if key else None
                fire_alert(sec, title, src, tag, match, self.delta_map.get(key))
                n += 1
                self.alerts += 1
        return n


async def run_loop(args: argparse.Namespace) -> None:
    cp = Cockpit(args.pages)
    print(f"News-Speed Cockpit: interval={args.interval}s llm={args.llm} model={args.model}"
          f" | ALERTS ONLY, never trades.", file=sys.stderr)
    cycle = 0
    with httpx.Client(timeout=30.0, headers={"User-Agent": "phantom-copy/news"}) as cl:
        while True:
            cycle += 1
            if (cycle - 1) % args.market_refresh == 0:
                cp.refresh_markets(cl)
            n = await asyncio.to_thread(cp.cycle, cl, args)
            print(f"[cycle {cycle}] new_alerts={n} total={cp.alerts} "
                  f"headlines_seen={len(cp.seen)} markets_indexed={len(cp.idx)}",
                  file=sys.stderr)
            if args.cycles and cycle >= args.cycles:
                break
            await asyncio.sleep(args.interval)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="News-Speed Discretionary Cockpit (alerts only).")
    p.add_argument("--interval", type=float, default=60.0, help="Seconds between polls.")
    p.add_argument("--cycles", type=int, default=0, help="Stop after N cycles (0 = forever).")
    p.add_argument("--no-llm", dest="llm", action="store_false",
                   help="Use deterministic keyword tagging instead of the LLM (fast test).")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--market-refresh", type=int, default=5, help="Re-index markets every N cycles.")
    p.add_argument("--pages", type=int, default=12, help="Kalshi event pages to index.")
    p.add_argument("--max-llm", type=int, default=8, help="Max LLM tag calls per cycle.")
    args = p.parse_args(argv)
    asyncio.run(run_loop(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
