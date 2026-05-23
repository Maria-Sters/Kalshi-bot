"""Cleveland Fed CPI-nowcast cockpit signal -- alert when the daily nowcast drifts while
Kalshi's CPI book may be stale. ALERTS ONLY; you judge and trade manually.

The Cleveland Fed Inflation Nowcast updates daily on high-frequency oil/gas data (free,
keyless JSON). A thin Kalshi CPI book can lag intra-month. This polls the nowcast and, when
CPI/PCE drifts >= --min-move pp since last seen, fires an alert with the new nowcast value
and the current Kalshi CPI contract bins/prices -- for YOU to judge whether Kalshi has
reacted yet.

HONESTY: this is NOT a validated edge. CPI markets are efficient at the aggregate (Fed FEDS
2026-010), monthly resolution makes it unvalidatable as a bot, and the nowcast is public.
The only plausible angle is intra-month drift vs a slow thin book -- a human-judged lead in
the informed-taker lane. No fabricated probability; you map the nowcast to the bin and decide.

Run:
    uv run python scripts/nowcast_signal.py --interval 3600
    uv run python scripts/nowcast_signal.py --cycles 1 --always-show   # one-shot snapshot
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime

import cross_venue_monitor as cvm
import httpx

UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")}
BASE = "https://www.clevelandfed.org/-/media/files/webcharts/inflationnowcasting"
NOWCAST_FILES = {"MoM": f"{BASE}/nowcast_month.json?sc_lang=en",
                 "YoY": f"{BASE}/nowcast_year.json?sc_lang=en"}
KAL = "https://api.elections.kalshi.com/trade-api/v2"


def fetch_nowcast(cl: httpx.Client) -> dict[tuple[str, str], tuple[str, float]]:
    """-> {(horizon, series_name): (period, latest_value)} from the Cleveland Fed JSON."""
    out: dict[tuple[str, str], tuple[str, float]] = {}
    for horizon, url in NOWCAST_FILES.items():
        try:
            d = cl.get(url, headers=UA, timeout=40.0).json()
        except (httpx.HTTPError, ValueError):
            continue
        if not isinstance(d, list) or not d:
            continue
        cur = d[-1]
        period = str(cur.get("chart", {}).get("subcaption", "?"))
        for s in cur.get("dataset", []):
            nm = str(s.get("seriesname", ""))
            if nm.lower().startswith("actual"):  # actuals are blank until BLS release
                continue
            vals = [x.get("value") for x in s.get("data", []) if x.get("value") not in (None, "")]
            if vals:
                out[(horizon, nm)] = (period, float(vals[-1]))
    return out


def fetch_kalshi_cpi(cl: httpx.Client, series: str) -> list[tuple[str, float | None, float | None]]:
    try:
        r = cl.get(f"{KAL}/markets", params={"series_ticker": series, "status": "open",
                                             "limit": 100}, timeout=30.0)
        markets = r.json().get("markets", []) if r.status_code == 200 else []
    except httpx.HTTPError:
        return []
    rows = []
    for m in markets:
        lbl = cvm.asc(m.get("yes_sub_title") or m.get("title") or "")
        rows.append((lbl, cvm.f(m.get("yes_bid_dollars")), cvm.f(m.get("yes_ask_dollars"))))
    return rows


def fire_alert(moves: dict, snapshot: dict, kalshi_rows: list, series: str) -> None:
    sys.stdout.write("\a")  # bell
    print("\n" + "=" * 72)
    tag = "CPI-NOWCAST SHIFT" if moves else "CPI-NOWCAST SNAPSHOT"
    print(f"  >>> {tag}  {datetime.now(UTC):%Y-%m-%d %H:%M}Z")
    shown = moves if moves else snapshot
    for (h, nm), val in sorted(shown.items()):
        if moves:
            old, new = val
            print(f"  {h:3s} {nm:22s} {old:+.3f}% -> {new:+.3f}%   (drift {new - old:+.3f}pp)")
        else:
            period, v = val
            print(f"  {h:3s} {nm:22s} {v:+.3f}%   (nowcast for {period})")
    if kalshi_rows:
        print(f"  Kalshi {series} open bins -- has the book moved with the nowcast?")
        for lbl, kb, ka in kalshi_rows[:10]:
            print(f"    {lbl[:44]:44s} YES {cvm.ba(kb, ka)}")
    else:
        print(f"  Kalshi {series}: no open markets found (try a different --kalshi-series)")
    print("  ACTION: map the nowcast to the matching bin; if Kalshi looks stale, decide "
          "manually. NOT a validated edge -- your judgment.")
    print("=" * 72, flush=True)


class NowcastCockpit:
    def __init__(self) -> None:
        self.last: dict[tuple[str, str], tuple[str, float]] = {}

    def cycle(self, cl: httpx.Client, args: argparse.Namespace) -> int:
        nc = fetch_nowcast(cl)
        if not nc:
            print("  (nowcast fetch failed this cycle)", file=sys.stderr)
            return 0
        moves = {}
        for key, (period, val) in nc.items():
            prev = self.last.get(key)
            if prev is not None and abs(val - prev[1]) >= args.min_move:
                moves[key] = (prev[1], val)
            self.last[key] = (period, val)
        cpi = nc.get(("MoM", "CPI Inflation"))
        if cpi:
            print(f"[{datetime.now(UTC):%H:%M}Z] CPI MoM nowcast={cpi[1]:.3f}% ({cpi[0]}) "
                  f"| drifts>={args.min_move}pp: {len(moves)}", file=sys.stderr)
        if moves or args.always_show:
            fire_alert(moves, nc, fetch_kalshi_cpi(cl, args.kalshi_series), args.kalshi_series)
        return len(moves)


async def run_loop(args: argparse.Namespace) -> None:
    cp = NowcastCockpit()
    print(f"CPI-nowcast cockpit: interval={args.interval}s series={args.kalshi_series} "
          f"| ALERTS ONLY, never trades.", file=sys.stderr)
    cycle = 0
    with httpx.Client(follow_redirects=True) as cl:
        while True:
            cycle += 1
            await asyncio.to_thread(cp.cycle, cl, args)
            if args.cycles and cycle >= args.cycles:
                break
            await asyncio.sleep(args.interval)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Cleveland Fed CPI-nowcast cockpit signal.")
    p.add_argument("--interval", type=float, default=3600.0, help="Seconds between polls.")
    p.add_argument("--cycles", type=int, default=0, help="Stop after N cycles (0 = forever).")
    p.add_argument("--min-move", type=float, default=0.03, help="pp drift to alert on.")
    p.add_argument("--kalshi-series", default="KXCPIYOY", help="Kalshi CPI series to display.")
    p.add_argument("--always-show", action="store_true", help="Snapshot even without a drift.")
    args = p.parse_args(argv)
    asyncio.run(run_loop(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
