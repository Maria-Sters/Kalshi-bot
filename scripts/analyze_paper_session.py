"""Analyze a paper-trading session's JSONL log vs the backtest expectation.

Sprint 5 Day 8 follow-up. `paper_trade_b_prefix.py` writes a JSONL
trade log (one `{"event":"entry",...}` per booked position, one
`{"event":"settle",...}` per resolved position). This script reads
one or more such logs, pairs entries with their settlements, and
reports realized stats broken down by side / edge band / time-to-
close band — then compares to the backtest's cap-weighted +0.21
(min_edge=10c) so the operator can decide whether paper matches
backtest before flipping on `--live`.

Reads only; no network. The pairing + summary logic is pure and
unit-tested; the CLI is a thin wrapper.

Usage:
    uv run python scripts/analyze_paper_session.py \\
        --log data/paper_trades/paper_20260520_200000.jsonl

    # Combine multiple sessions:
    uv run python scripts/analyze_paper_session.py \\
        --log data/paper_trades/paper_a.jsonl \\
        --log data/paper_trades/paper_b.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

# Backtest reference (from the Day 8 sensitivity sweep at min_edge=10c).
BACKTEST_CAP_WEIGHTED_RETURN = 0.209
BACKTEST_WIN_RATE_ALL = 0.523

EDGE_BANDS = [
    (10.0, 20.0, "[10,20)"),
    (20.0, 1e9, ">=20"),
    (0.0, 10.0, "[0,10)"),       # below the recommended gate (shouldn't appear)
]

SEC_BANDS = [
    (300.0, 600.0, "5-10 min"),
    (1800.0, 3600.0, "30-60 min"),
    (0.0, 300.0, "<5 min"),       # shouldn't appear under the gate
    (600.0, 1800.0, "10-30 min"),  # shouldn't appear under the gate
]


@dataclass(slots=True)
class PairedTrade:
    """An entry paired with its settlement."""
    ticker: str
    kalshi_side: str          # "yes" | "no"
    edge_cents: float
    seconds_to_close: float
    entry_price_cents: int
    won: bool
    pnl_cents: float
    risk_cents: float


def load_events(paths: list[Path]) -> list[dict]:
    """Read all JSONL rows from the given log files (in order)."""
    out: list[dict] = []
    for path in paths:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return out


def pair_entries_settlements(events: list[dict]) -> list[PairedTrade]:
    """Join entry rows with their settle rows by ticker.

    An entry without a matching settle is dropped (still open at log
    end). A settle without a matching entry is dropped (shouldn't
    happen). When a ticker repeats, the latest entry before its settle
    wins (one-trade-per-bin makes repeats unlikely within a session).
    """
    entries: dict[str, dict] = {}
    paired: list[PairedTrade] = []
    for ev in events:
        kind = ev.get("event")
        ticker = ev.get("ticker")
        if not isinstance(ticker, str):
            continue
        if kind == "entry":
            entries[ticker] = ev
        elif kind == "settle":
            entry = entries.get(ticker)
            if entry is None:
                continue
            paired.append(PairedTrade(
                ticker=ticker,
                kalshi_side=str(entry.get("kalshi_side", "")),
                edge_cents=float(entry.get("edge_cents", 0.0)),
                seconds_to_close=float(entry.get("seconds_to_close", 0.0)),
                entry_price_cents=int(entry.get("entry_price_cents", 0)),
                won=bool(ev.get("won", False)),
                pnl_cents=float(ev.get("pnl_cents", 0.0)),
                risk_cents=float(ev.get("risk_cents", 0.0)),
            ))
    return paired


def _band_label(value: float, bands: list[tuple[float, float, str]]) -> str:
    for lo, hi, label in bands:
        if lo <= value < hi:
            return label
    return "other"


@dataclass(slots=True)
class GroupStats:
    label: str
    n: int
    wins: int
    pnl_cents: float
    risk_cents: float

    @property
    def win_rate(self) -> float:
        return self.wins / self.n if self.n else 0.0

    @property
    def cap_weighted(self) -> float:
        return self.pnl_cents / self.risk_cents if self.risk_cents else 0.0


def _group(trades: list[PairedTrade], key) -> dict[str, GroupStats]:
    groups: dict[str, GroupStats] = {}
    for t in trades:
        label = key(t)
        g = groups.get(label)
        if g is None:
            g = GroupStats(label=label, n=0, wins=0, pnl_cents=0.0, risk_cents=0.0)
            groups[label] = g
        g.n += 1
        g.wins += 1 if t.won else 0
        g.pnl_cents += t.pnl_cents
        g.risk_cents += t.risk_cents
    return groups


def _print_group(title: str, groups: dict[str, GroupStats]) -> None:
    if not groups:
        return
    print(f"\n  {title}:")
    print(f"    {'group':14} {'n':>4} {'wins':>5} {'win%':>6} "
          f"{'pnl(c)':>9} {'risk(c)':>9} {'cap_wt':>8}")
    for g in sorted(groups.values(), key=lambda x: -x.n):
        print(f"    {g.label:14} {g.n:>4} {g.wins:>5} {g.win_rate:>6.1%} "
              f"{g.pnl_cents:>+9.1f} {g.risk_cents:>9.1f} {g.cap_weighted:>+8.4f}")


def summarize(trades: list[PairedTrade]) -> dict[str, object]:
    """Top-level aggregate stats for the session."""
    n = len(trades)
    wins = sum(1 for t in trades if t.won)
    pnl = sum(t.pnl_cents for t in trades)
    risk = sum(t.risk_cents for t in trades)
    return {
        "n": n,
        "wins": wins,
        "win_rate": wins / n if n else 0.0,
        "pnl_cents": pnl,
        "risk_cents": risk,
        "cap_weighted": pnl / risk if risk else 0.0,
    }


def _print_report(events: list[dict], trades: list[PairedTrade]) -> None:
    n_entries = sum(1 for e in events if e.get("event") == "entry")
    n_settles = sum(1 for e in events if e.get("event") == "settle")
    print("=== Paper session analysis ===")
    print(f"  entries logged:   {n_entries}")
    print(f"  settles logged:   {n_settles}")
    print(f"  paired (settled): {len(trades)}")
    print(f"  still open:       {n_entries - len(trades)}")

    if not trades:
        print("\n  No settled paper trades to analyze yet.")
        print("  (Run a longer session spanning at least one event close.)")
        return

    s = summarize(trades)
    print()
    print(f"  settled trades:   {s['n']}")
    print(f"  win rate:         {s['win_rate']:.1%}")
    print(f"  total PnL:        {s['pnl_cents']:+,.1f}c "
          f"(${float(s['pnl_cents']) / 100:+,.2f})")
    print(f"  capital at risk:  {s['risk_cents']:,.1f}c")
    print(f"  cap-weighted ret: {s['cap_weighted']:+.4f}")

    _print_group(
        "By side",
        _group(trades, lambda t: t.kalshi_side or "?"),
    )
    _print_group(
        "By edge band",
        _group(trades, lambda t: _band_label(abs(t.edge_cents), EDGE_BANDS)),
    )
    _print_group(
        "By time-to-close band",
        _group(trades, lambda t: _band_label(t.seconds_to_close, SEC_BANDS)),
    )

    # Backtest comparison.
    cw = float(s["cap_weighted"])
    wr = float(s["win_rate"])
    print()
    print("  === vs backtest (min_edge=10c reference) ===")
    print(f"    cap-weighted: paper {cw:+.4f}  vs  backtest "
          f"{BACKTEST_CAP_WEIGHTED_RETURN:+.4f}")
    print(f"    win rate:     paper {wr:.1%}  vs  backtest "
          f"{BACKTEST_WIN_RATE_ALL:.1%}")
    if s["n"] < 30:
        print(f"    NOTE: only {s['n']} settled trades — too few to conclude. "
              f"Run a longer session (target 50+ settled).")
    elif cw >= BACKTEST_CAP_WEIGHTED_RETURN * 0.5:
        print("    VERDICT: paper PnL is in line with backtest "
              "(>= 50% of expected cap-weighted return). Proceed toward --live.")
    elif cw > 0:
        print("    VERDICT: paper is POSITIVE but below backtest — investigate "
              "slippage/fees before scaling.")
    else:
        print("    VERDICT: paper is NEGATIVE — do NOT go live. The backtest "
              "edge isn't translating; investigate (slippage, settlement proxy, "
              "regime shift).")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--log", type=Path, action="append", required=True,
        help="Path to a paper-session JSONL log (repeatable).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    missing = [p for p in args.log if not p.is_file()]
    if missing:
        for p in missing:
            print(f"ERROR: log not found at {p}", file=sys.stderr)
        return 2
    events = load_events(args.log)
    trades = pair_entries_settlements(events)
    _print_report(events, trades)
    return 0


if __name__ == "__main__":
    sys.exit(main())
