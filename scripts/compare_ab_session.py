"""Read-only A/B comparator for B-prefix paper sessions.

Compares a CONTROL cohort (dual-band) against a TREATMENT cohort (e.g.
30-60 min only), reusing the SAME proven entry/settle pairing as
`analyze_paper_session.py` - events "entry"/"settle", the fixed-point
fields `pnl_cents`/`risk_cents`/`edge_cents`, and the real
capital-weighted ratio `total_pnl_cents / total_risk_cents`.

Prints a side-by-side table + a macro recommendation measured against
the live-arming bar (the EXACT thresholds `LiveExecutionGuard` gate 1
enforces, imported from that module so they can't drift).

READ-ONLY BY CONSTRUCTION. This script never writes the
`paper_validation_passed.json` arming token - it does not even import
`write_verdict`, so it cannot arm anything. Arming stays a deliberate
human action: after reading this output, run `write_verdict(...)` by
hand if (and only if) you concur.

Usage:
    uv run python scripts/compare_ab_session.py \\
        --control   data/paper_trades/overnight_20260520_185820.jsonl \\
        --control   data/paper_trades/overnight_20260521_114857.jsonl \\
        --treatment data/paper_trades/overnight_20260521_125750.jsonl
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path

# The arming bar - imported from the guard so the comparator and gate 1
# can never disagree on what "ready to arm" means. NOTE: only the
# thresholds are imported; write_verdict is deliberately NOT imported.
from phantom.execution.live_executor import (
    DEFAULT_MIN_CAP_WEIGHTED_RETURN,
    DEFAULT_MIN_SETTLED_TRADES,
)

# Reuse the PROVEN pairing/summary logic directly from the analyzer
# script (loaded as a module - the same importlib pattern the tests use).
_HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location(
    "analyze_paper_session", _HERE / "analyze_paper_session.py",
)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - import guard
    raise ImportError("cannot load analyze_paper_session.py")
_aps = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("analyze_paper_session", _aps)
_SPEC.loader.exec_module(_aps)

BACKTEST_CAP_WEIGHTED: float = _aps.BACKTEST_CAP_WEIGHTED_RETURN


@dataclass(slots=True)
class ArmStats:
    """Summary of one A/B arm (analyzer `summarize` + avg |edge|)."""
    label: str
    n_entries: int     # entries logged (incl. still-open)
    n: int             # settled (paired) trades
    win_rate: float
    cap_weighted: float
    pnl_cents: float
    risk_cents: float
    avg_abs_edge: float


def _arm_stats(label: str, paths: list[Path]) -> ArmStats:
    """Pair + summarize one arm. Missing logs are warned + treated as
    empty (an A/B arm may legitimately have booked nothing yet)."""
    existing: list[Path] = []
    for p in paths:
        if p.is_file():
            existing.append(p)
        else:
            print(
                f"  [warn] {label}: log not found, treating as empty: {p}",
                file=sys.stderr,
            )
    events = _aps.load_events(existing)
    trades = _aps.pair_entries_settlements(events)
    s = _aps.summarize(trades)
    avg_abs_edge = (
        sum(abs(t.edge_cents) for t in trades) / len(trades) if trades else 0.0
    )
    n_entries = sum(1 for e in events if e.get("event") == "entry")
    return ArmStats(
        label=label,
        n_entries=n_entries,
        n=int(s["n"]),
        win_rate=float(s["win_rate"]),
        cap_weighted=float(s["cap_weighted"]),
        pnl_cents=float(s["pnl_cents"]),
        risk_cents=float(s["risk_cents"]),
        avg_abs_edge=avg_abs_edge,
    )


@dataclass(slots=True)
class ArmGate:
    """Whether an arm clears the mechanical arming bar (pure check)."""
    meets: bool
    size_ok: bool
    pnl_ok: bool


def evaluate_arm(
    stats: ArmStats,
    *,
    min_settled: int = DEFAULT_MIN_SETTLED_TRADES,
    min_cap_weighted: float = DEFAULT_MIN_CAP_WEIGHTED_RETURN,
) -> ArmGate:
    """Pure: does this arm meet n>=min_settled AND cap-weighted>=min?"""
    size_ok = stats.n >= min_settled
    pnl_ok = stats.cap_weighted >= min_cap_weighted
    return ArmGate(meets=size_ok and pnl_ok, size_ok=size_ok, pnl_ok=pnl_ok)


def _pct(s: ArmStats) -> str:
    return f"{s.win_rate * 100:.1f}%" if s.n else "n/a"


def _cw(s: ArmStats) -> str:
    return f"{s.cap_weighted:+.4f}" if s.n else "n/a"


def _edge(s: ArmStats) -> str:
    return f"{s.avg_abs_edge:.1f}" if s.n else "n/a"


def print_comparison(
    control: ArmStats,
    treatment: ArmStats,
    *,
    min_settled: int,
    min_cap_weighted: float,
) -> None:
    print("=" * 66)
    print("B-PREFIX ALPHA - A/B SESSION COMPARISON (read-only)")
    print("=" * 66)
    print(f"{'Metric':<22} | {control.label:>18} | {treatment.label:>18}")
    print("-" * 66)
    rows = [
        ("entries logged", str(control.n_entries), str(treatment.n_entries)),
        ("settled trades (n)", str(control.n), str(treatment.n)),
        ("win rate", _pct(control), _pct(treatment)),
        ("cap-weighted PnL/$", _cw(control), _cw(treatment)),
        ("total PnL (c)", f"{control.pnl_cents:+.1f}", f"{treatment.pnl_cents:+.1f}"),
        ("net realized (USD)",
         f"${control.pnl_cents / 100:+.2f}", f"${treatment.pnl_cents / 100:+.2f}"),
        ("total risk (c)", f"{control.risk_cents:.1f}", f"{treatment.risk_cents:.1f}"),
        ("avg |edge| (c)", _edge(control), _edge(treatment)),
    ]
    for name, cval, tval in rows:
        print(f"{name:<22} | {cval:>18} | {tval:>18}")
    print("-" * 66)
    print(f"backtest reference cap-weighted: {BACKTEST_CAP_WEIGHTED:+.4f}")
    print(
        f"arming bar: n >= {min_settled}  AND  "
        f"cap-weighted >= {min_cap_weighted:+.2f}"
    )


def macro_recommendation(
    control: ArmStats,
    treatment: ArmStats,
    *,
    min_settled: int,
    min_cap_weighted: float,
) -> list[str]:
    """Pure: build the recommendation text. NEVER writes anything."""
    cg = evaluate_arm(control, min_settled=min_settled, min_cap_weighted=min_cap_weighted)
    tg = evaluate_arm(treatment, min_settled=min_settled, min_cap_weighted=min_cap_weighted)
    lines: list[str] = []

    def _status(label: str, st: ArmStats, g: ArmGate) -> str:
        if st.n == 0:
            return f"  {label:<10} no settled trades yet - too early to judge."
        if g.meets:
            return f"  {label:<10} MEETS BAR  (n {st.n}, cap-wt {st.cap_weighted:+.4f})"
        miss = []
        if not g.size_ok:
            miss.append(f"n {st.n}<{min_settled}")
        if not g.pnl_ok:
            miss.append(f"cap-wt {st.cap_weighted:+.4f}<{min_cap_weighted:+.2f}")
        return f"  {label:<10} below bar  ({', '.join(miss)})"

    lines.append(_status("CONTROL", control, cg))
    lines.append(_status("TREATMENT", treatment, tg))
    lines.append("")

    if control.n and treatment.n:
        delta = treatment.cap_weighted - control.cap_weighted
        verb = "ABOVE" if delta > 0 else "below"
        lines.append(
            f"  Treatment cap-weighted is {abs(delta):.4f} {verb} control "
            f"({treatment.cap_weighted:+.4f} vs {control.cap_weighted:+.4f})."
        )
    elif control.n:
        lines.append("  Treatment has no settled trades yet - cannot compare arms.")
    elif treatment.n:
        lines.append("  Control has no settled trades yet - cannot compare arms.")

    if control.n and control.cap_weighted < BACKTEST_CAP_WEIGHTED * 0.5:
        lines.append(
            f"  Control is tracking BELOW half the backtest "
            f"({control.cap_weighted:+.4f} vs {BACKTEST_CAP_WEIGHTED:+.4f}) "
            f"- the live edge is not holding."
        )

    lines.append("")
    if cg.meets or tg.meets:
        winner = "CONTROL" if cg.meets else "TREATMENT"
        st = control if cg.meets else treatment
        lines.append(f"  >>> {winner} clears the MECHANICAL bar - but arming is STILL a")
        lines.append("      manual decision. Review for edge decay / regime / sample")
        lines.append("      quality FIRST, then arm by hand (this script will not):")
        lines.append("")
        lines.append("        from pathlib import Path")
        lines.append("        from phantom.execution.live_executor import (")
        lines.append("            PaperValidationVerdict, write_verdict)")
        lines.append("        write_verdict(")
        lines.append("            Path('data/live/paper_validation_passed.json'),")
        lines.append("            PaperValidationVerdict(")
        lines.append(f"                passed=True, settled_trades={st.n},")
        lines.append(f"                cap_weighted_return={st.cap_weighted:.4f},")
        lines.append("                approved_by='YOU', approved_at='<iso8601>',")
        lines.append("                note='<why you concur>'))")
    else:
        lines.append("  >>> NEITHER arm clears the bar. KEEP THE SYSTEM DISARMED.")

    lines.append("")
    lines.append("  (Read-only: this script never writes paper_validation_passed.json.)")
    return lines


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--control", type=Path, action="append", required=True,
        help="Control-arm (dual-band) JSONL log (repeatable).",
    )
    p.add_argument(
        "--treatment", type=Path, action="append", required=True,
        help="Treatment-arm (e.g. 30-60 min) JSONL log (repeatable).",
    )
    p.add_argument("--min-settled", type=int, default=DEFAULT_MIN_SETTLED_TRADES)
    p.add_argument(
        "--min-cap-weighted", type=float, default=DEFAULT_MIN_CAP_WEIGHTED_RETURN,
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    control = _arm_stats("Control", args.control)
    treatment = _arm_stats("Treatment(30-60m)", args.treatment)
    print_comparison(
        control, treatment,
        min_settled=args.min_settled, min_cap_weighted=args.min_cap_weighted,
    )
    print()
    print("MACRO RECOMMENDATION")
    for line in macro_recommendation(
        control, treatment,
        min_settled=args.min_settled, min_cap_weighted=args.min_cap_weighted,
    ):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
