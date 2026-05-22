"""Diagnose the B-prefix live decay: why did backtest +0.21 -> live negative?

Tests the prime suspect — MODEL CALIBRATION. The log-normal gate emits an
implied P(YES) = P(settlement lands in [floor, cap]). If that systematically
exceeds the REALIZED settle-in-bin rate, the model is overconfident about
bins containing settlement — which is what happens when realized vol exceeds
the sigma the model fed in (distribution too narrow), or when spot drifts.

Reads the live control JSONL (entry implied_prob/sigma + settle settled_yes),
buckets by implied prob, and prints model-vs-realized. Optionally compares
the live sigma regime to the backtest CSV. Read-only.

Usage:
    uv run python scripts/diagnose_decay.py \\
        --log data/paper_trades/overnight_20260520_185820.jsonl \\
        --log data/paper_trades/overnight_20260521_114857.jsonl \\
        --csv data/experiments/alpha_source_2026-05-18_2026-05-20.csv
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location(
    "analyze_paper_session", _HERE / "analyze_paper_session.py",
)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover
    raise ImportError("cannot load analyze_paper_session.py")
_aps = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("analyze_paper_session", _aps)
_SPEC.loader.exec_module(_aps)


@dataclass(slots=True)
class DiagTrade:
    implied: float        # model P(YES) at entry
    sigma: float          # annualized vol the model used
    side: str             # "yes" | "no"
    settled_yes: bool


def paired_diag(events: list[dict]) -> list[DiagTrade]:
    """Pair entry(implied/sigma/side) with settle(settled_yes) by ticker."""
    entries: dict[str, dict] = {}
    out: list[DiagTrade] = []
    for ev in events:
        t = ev.get("ticker")
        if not isinstance(t, str):
            continue
        if ev.get("event") == "entry":
            entries[t] = ev
        elif ev.get("event") == "settle":
            e = entries.get(t)
            if e is None:
                continue
            out.append(DiagTrade(
                implied=float(e.get("implied_prob", 0.0)),
                sigma=float(e.get("sigma_annualized", 0.0)),
                side=str(e.get("kalshi_side", "")),
                settled_yes=bool(ev.get("settled_yes", False)),
            ))
    return out


def _rate(trades: list[DiagTrade]) -> float:
    return sum(1 for t in trades if t.settled_yes) / len(trades) if trades else 0.0


def print_calibration(trades: list[DiagTrade]) -> None:
    print("=" * 64)
    print("MODEL CALIBRATION (live control): implied P(YES) vs realized")
    print("=" * 64)
    if not trades:
        print("  no settled trades")
        return
    mean_implied = statistics.mean(t.implied for t in trades)
    realized = _rate(trades)
    print(f"  trades:                 {len(trades)}")
    print(f"  mean model implied:     {mean_implied:.3f}")
    print(f"  realized settle-YES:    {realized:.3f}")
    print(f"  calibration gap:        {mean_implied - realized:+.3f}  "
          f"(model {'OVER' if mean_implied > realized else 'under'}-estimates)")
    print()
    print("  by implied-prob bucket:")
    print(f"    {'bucket':<12} {'n':>4} {'mean impl':>10} {'realized':>10} {'gap':>8}")
    for lo, hi in [(0.1, 0.2), (0.2, 0.3), (0.3, 0.4), (0.4, 0.5)]:
        b = [t for t in trades if lo <= t.implied < hi]
        if not b:
            continue
        mi = statistics.mean(t.implied for t in b)
        rz = _rate(b)
        print(f"    [{lo:.1f},{hi:.1f})   {len(b):>4} {mi:>10.3f} "
              f"{rz:>10.3f} {mi - rz:>+8.3f}")
    print()
    print("  by side the model took:")
    for side in ("yes", "no"):
        s = [t for t in trades if t.side == side]
        if not s:
            continue
        mi = statistics.mean(t.implied for t in s)
        rz = _rate(s)
        # For a YES bet the model wants settled_yes; for NO it wants settled_no.
        want = rz if side == "yes" else (1 - rz)
        print(f"    {side.upper():<4} n={len(s):<3} mean implied {mi:.3f}  "
              f"realized settle-YES {rz:.3f}  model-was-right {want:.1%}")


def print_sigma_regime(trades: list[DiagTrade], csv_path: Path | None) -> None:
    print()
    print("=" * 64)
    print("SIGMA REGIME: live (what the model used) vs backtest")
    print("=" * 64)
    live_sigmas = [t.sigma for t in trades if t.sigma > 0]
    if live_sigmas:
        print(f"  live  n={len(live_sigmas):<4} "
              f"mean {statistics.mean(live_sigmas):.3f}  "
              f"median {statistics.median(live_sigmas):.3f}  "
              f"min {min(live_sigmas):.3f}  max {max(live_sigmas):.3f}")
    if csv_path is None:
        print("  (no --csv given; skipping backtest sigma comparison)")
        return
    bt: list[float] = []
    with csv_path.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            try:
                s = float(row["sigma_annualized"])
            except (KeyError, TypeError, ValueError):
                continue
            if s > 0:
                bt.append(s)
    if bt:
        print(f"  bt    n={len(bt):<4} "
              f"mean {statistics.mean(bt):.3f}  "
              f"median {statistics.median(bt):.3f}  "
              f"min {min(bt):.3f}  max {max(bt):.3f}")
        if live_sigmas:
            d = statistics.mean(live_sigmas) - statistics.mean(bt)
            print(f"  live mean sigma is {d:+.3f} vs backtest "
                  f"({'higher' if d > 0 else 'lower'} realized vol regime)")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--log", type=Path, action="append", required=True,
                   help="Control-arm JSONL log (repeatable).")
    p.add_argument("--csv", type=Path, default=None,
                   help="Backtest alpha_source CSV for sigma comparison.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    existing = [p for p in args.log if p.is_file()]
    events = _aps.load_events(existing)
    trades = paired_diag(events)
    print_calibration(trades)
    print_sigma_regime(trades, args.csv if args.csv and args.csv.is_file() else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
