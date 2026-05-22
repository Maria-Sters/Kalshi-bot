"""Tests for scripts/diagnose_decay.py — the calibration diagnostic.

Covers the pure pairing + rate logic (the print functions are thin I/O
wrappers exercised via a smoke test).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "diagnose_decay", _HERE / "scripts" / "diagnose_decay.py",
)
assert _SPEC is not None and _SPEC.loader is not None
dd = importlib.util.module_from_spec(_SPEC)
sys.modules["diagnose_decay"] = dd
_SPEC.loader.exec_module(dd)


def _entry(ticker: str, *, implied: float, sigma: float, side: str) -> dict:
    return {
        "event": "entry", "ticker": ticker, "implied_prob": implied,
        "sigma_annualized": sigma, "kalshi_side": side,
    }


def _settle(ticker: str, *, settled_yes: bool) -> dict:
    return {"event": "settle", "ticker": ticker, "settled_yes": settled_yes}


def test_paired_diag_extracts_entry_and_settle_fields() -> None:
    events = [
        _entry("T1", implied=0.25, sigma=0.30, side="yes"),
        _settle("T1", settled_yes=False),
        _entry("T2", implied=0.18, sigma=0.28, side="no"),
        _settle("T2", settled_yes=True),
    ]
    trades = dd.paired_diag(events)
    assert len(trades) == 2
    assert trades[0].implied == 0.25
    assert trades[0].sigma == 0.30
    assert trades[0].side == "yes"
    assert trades[0].settled_yes is False
    assert trades[1].side == "no"
    assert trades[1].settled_yes is True


def test_paired_diag_drops_entry_without_settle() -> None:
    events = [_entry("T1", implied=0.2, sigma=0.3, side="yes")]
    assert dd.paired_diag(events) == []


def test_paired_diag_ignores_settle_without_entry() -> None:
    events = [_settle("Z", settled_yes=True)]
    assert dd.paired_diag(events) == []


def test_rate_is_settled_yes_fraction() -> None:
    trades = [
        dd.DiagTrade(implied=0.2, sigma=0.3, side="yes", settled_yes=True),
        dd.DiagTrade(implied=0.2, sigma=0.3, side="no", settled_yes=False),
        dd.DiagTrade(implied=0.2, sigma=0.3, side="yes", settled_yes=True),
    ]
    assert abs(dd._rate(trades) - 2.0 / 3.0) < 1e-9
    assert dd._rate([]) == 0.0


def test_print_calibration_smoke(capsys) -> None:
    trades = [
        dd.DiagTrade(implied=0.25, sigma=0.3, side="yes", settled_yes=False),
        dd.DiagTrade(implied=0.18, sigma=0.28, side="no", settled_yes=True),
    ]
    dd.print_calibration(trades)
    out = capsys.readouterr().out
    assert "MODEL CALIBRATION" in out
    assert "calibration gap" in out


def test_parse_args_requires_log() -> None:
    import pytest
    with pytest.raises(SystemExit):
        dd._parse_args([])  # --log is required
    args = dd._parse_args(["--log", "a.jsonl", "--log", "b.jsonl"])
    assert [str(p) for p in args.log] == ["a.jsonl", "b.jsonl"]
    assert args.csv is None
