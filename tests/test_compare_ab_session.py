"""Tests for scripts/compare_ab_session.py — the read-only A/B comparator.

Two safety invariants are the point of this suite:
  1. The module never imports `write_verdict` (cannot arm).
  2. Running main() on PASSING data does not create the arming token.
Plus correctness: cap-weighted == total_pnl_cents / total_risk_cents,
reusing analyze_paper_session.py's proven entry/settle pairing.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

# Load the script as a module (same pattern as the other script tests).
_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "compare_ab_session", _HERE / "scripts" / "compare_ab_session.py",
)
assert _SPEC is not None and _SPEC.loader is not None
cas = importlib.util.module_from_spec(_SPEC)
sys.modules["compare_ab_session"] = cas
_SPEC.loader.exec_module(cas)


# -------------------- log fixtures (real JSONL shape) --------------------


def _entry(ticker: str, *, edge_cents: float = 15.0, sec: float = 2000.0,
           side: str = "yes", price: int = 24) -> dict:
    return {
        "event": "entry", "ticker": ticker, "kalshi_side": side,
        "edge_cents": edge_cents, "seconds_to_close": sec,
        "entry_price_cents": price,
    }


def _settle(ticker: str, *, won: bool, pnl_cents: float, risk_cents: float) -> dict:
    return {
        "event": "settle", "ticker": ticker, "won": won,
        "settled_yes": won, "pnl_cents": pnl_cents, "risk_cents": risk_cents,
    }


def _write_log(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


# -------------------- correctness: cap-weighted = pnl/risk --------------------


def test_arm_stats_cap_weighted_is_pnl_over_risk(tmp_path: Path) -> None:
    log = tmp_path / "a.jsonl"
    _write_log(log, [
        _entry("T1"), _settle("T1", won=True, pnl_cents=50.0, risk_cents=24.0),
        _entry("T2"), _settle("T2", won=False, pnl_cents=-26.0, risk_cents=26.0),
    ])
    s = cas._arm_stats("Control", [log])
    assert s.n == 2
    assert s.pnl_cents == 24.0          # 50 - 26
    assert s.risk_cents == 50.0         # 24 + 26
    assert abs(s.cap_weighted - 24.0 / 50.0) < 1e-9   # NOT pnl/n
    assert abs(s.win_rate - 0.5) < 1e-9
    assert abs(s.avg_abs_edge - 15.0) < 1e-9


def test_arm_stats_pairs_only_settled(tmp_path: Path) -> None:
    """An entry with no settle is still-open, not counted as a trade."""
    log = tmp_path / "a.jsonl"
    _write_log(log, [
        _entry("T1"), _settle("T1", won=True, pnl_cents=10.0, risk_cents=20.0),
        _entry("T2"),  # open, no settle
    ])
    s = cas._arm_stats("Control", [log])
    assert s.n_entries == 2
    assert s.n == 1


def test_missing_log_treated_as_empty(tmp_path: Path) -> None:
    """A missing arm log warns + is treated as empty, not an error."""
    s = cas._arm_stats("Treatment", [tmp_path / "does_not_exist.jsonl"])
    assert s.n == 0
    assert s.n_entries == 0
    assert s.cap_weighted == 0.0


# -------------------- gate evaluation (pure) --------------------


def _stats(*, n: int, cw: float) -> cas.ArmStats:
    return cas.ArmStats(
        label="x", n_entries=n, n=n, win_rate=0.5, cap_weighted=cw,
        pnl_cents=cw * 100, risk_cents=100.0, avg_abs_edge=14.0,
    )


def test_evaluate_arm_meets_when_both_ok() -> None:
    g = cas.evaluate_arm(_stats(n=35, cw=0.25), min_settled=30, min_cap_weighted=0.10)
    assert g.meets and g.size_ok and g.pnl_ok


def test_evaluate_arm_fails_on_size() -> None:
    g = cas.evaluate_arm(_stats(n=5, cw=0.25), min_settled=30, min_cap_weighted=0.10)
    assert not g.meets and not g.size_ok and g.pnl_ok


def test_evaluate_arm_fails_on_pnl() -> None:
    g = cas.evaluate_arm(_stats(n=40, cw=0.04), min_settled=30, min_cap_weighted=0.10)
    assert not g.meets and g.size_ok and not g.pnl_ok


# -------------------- recommendation text --------------------


def test_recommendation_keep_disarmed_when_below_bar() -> None:
    control = _stats(n=45, cw=0.039)     # eroded, below bar
    treatment = _stats(n=0, cw=0.0)      # empty
    lines = cas.macro_recommendation(
        control, treatment, min_settled=30, min_cap_weighted=0.10,
    )
    text = "\n".join(lines)
    assert "KEEP THE SYSTEM DISARMED" in text
    assert "write_verdict(" not in text  # no arming recipe when nothing passes


def test_recommendation_shows_manual_recipe_when_meets() -> None:
    control = _stats(n=35, cw=0.25)      # clears the bar
    treatment = _stats(n=0, cw=0.0)
    lines = cas.macro_recommendation(
        control, treatment, min_settled=30, min_cap_weighted=0.10,
    )
    text = "\n".join(lines)
    assert "MEETS BAR" in text
    assert "manual decision" in text
    assert "write_verdict(" in text      # recipe shown, but human runs it


# -------------------- SAFETY invariants --------------------


def test_module_does_not_import_write_verdict() -> None:
    """The comparator cannot arm: write_verdict is never imported."""
    assert not hasattr(cas, "write_verdict")


def test_main_on_passing_data_never_touches_the_token(tmp_path: Path) -> None:
    """Even when an arm clears the bar, main() does not create the token."""
    rows: list[dict] = []
    for i in range(35):
        t = f"T{i}"
        rows.append(_entry(t))
        rows.append(_settle(t, won=True, pnl_cents=50.0, risk_cents=24.0))
    ctrl = tmp_path / "ctrl.jsonl"
    _write_log(ctrl, rows)
    trt = tmp_path / "trt.jsonl"
    _write_log(trt, [])  # empty treatment arm

    verdict = Path("data/live/paper_validation_passed.json")
    existed_before = verdict.exists()
    rc = cas.main(["--control", str(ctrl), "--treatment", str(trt)])
    assert rc == 0
    # Invariant: the run did not create (or delete) the arming token.
    assert verdict.exists() == existed_before


def test_table_includes_net_realized_usd(capsys) -> None:
    """Cosmetic 'net realized (USD)' row = pnl_cents / 100."""
    control = cas.ArmStats(
        label="Control", n_entries=45, n=45, win_rate=0.444,
        cap_weighted=0.039, pnl_cents=73.2, risk_cents=1876.0, avg_abs_edge=13.7,
    )
    treatment = cas.ArmStats(
        label="Treatment(30-60m)", n_entries=0, n=0, win_rate=0.0,
        cap_weighted=0.0, pnl_cents=0.0, risk_cents=0.0, avg_abs_edge=0.0,
    )
    cas.print_comparison(control, treatment, min_settled=30, min_cap_weighted=0.10)
    out = capsys.readouterr().out
    assert "net realized (USD)" in out
    assert "$+0.73" in out   # 73.2c -> $0.73
    assert "$+0.00" in out   # treatment empty


def test_parse_args_repeatable_and_defaults() -> None:
    args = cas._parse_args([
        "--control", "a.jsonl", "--control", "b.jsonl",
        "--treatment", "c.jsonl",
    ])
    assert [str(p) for p in args.control] == ["a.jsonl", "b.jsonl"]
    assert [str(p) for p in args.treatment] == ["c.jsonl"]
    assert args.min_settled == 30                       # from live_executor
    assert abs(args.min_cap_weighted - 0.10) < 1e-9     # from live_executor
