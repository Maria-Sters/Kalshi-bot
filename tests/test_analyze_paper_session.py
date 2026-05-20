"""Tests for scripts/analyze_paper_session.py pure logic."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

# Load the script as a module.
_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "analyze_paper_session", _HERE / "scripts" / "analyze_paper_session.py",
)
assert _SPEC is not None and _SPEC.loader is not None
aps = importlib.util.module_from_spec(_SPEC)
sys.modules["analyze_paper_session"] = aps
_SPEC.loader.exec_module(aps)


def _entry(ticker: str, *, side: str = "yes", edge: float = 15.0,
           sec: float = 500.0, entry_price: int = 24) -> dict:
    return {
        "event": "entry", "ticker": ticker, "kalshi_side": side,
        "edge_cents": edge, "seconds_to_close": sec,
        "entry_price_cents": entry_price,
    }


def _settle(ticker: str, *, won: bool, pnl: float, risk: float) -> dict:
    return {
        "event": "settle", "ticker": ticker, "won": won,
        "pnl_cents": pnl, "risk_cents": risk,
    }


# -------------------- load_events --------------------


def test_load_events_reads_jsonl(tmp_path: Path) -> None:
    p = tmp_path / "s.jsonl"
    p.write_text(
        json.dumps(_entry("A")) + "\n" + json.dumps(_settle("A", won=True, pnl=70, risk=24)) + "\n",
        encoding="utf-8",
    )
    events = aps.load_events([p])
    assert len(events) == 2
    assert events[0]["event"] == "entry"
    assert events[1]["event"] == "settle"


def test_load_events_skips_blank_and_malformed(tmp_path: Path) -> None:
    p = tmp_path / "s.jsonl"
    p.write_text(
        json.dumps(_entry("A")) + "\n\n" + "not json\n"
        + json.dumps(_settle("A", won=True, pnl=70, risk=24)) + "\n",
        encoding="utf-8",
    )
    events = aps.load_events([p])
    assert len(events) == 2  # blank + malformed skipped


def test_load_events_multiple_files_in_order(tmp_path: Path) -> None:
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    a.write_text(json.dumps(_entry("A")) + "\n", encoding="utf-8")
    b.write_text(json.dumps(_entry("B")) + "\n", encoding="utf-8")
    events = aps.load_events([a, b])
    assert [e["ticker"] for e in events] == ["A", "B"]


# -------------------- pair_entries_settlements --------------------


def test_pair_joins_entry_and_settle() -> None:
    events = [
        _entry("A", side="yes", edge=18.0, sec=500.0, entry_price=24),
        _settle("A", won=True, pnl=74.7, risk=24),
    ]
    paired = aps.pair_entries_settlements(events)
    assert len(paired) == 1
    t = paired[0]
    assert t.ticker == "A"
    assert t.kalshi_side == "yes"
    assert t.edge_cents == 18.0
    assert t.seconds_to_close == 500.0
    assert t.won is True
    assert t.pnl_cents == 74.7
    assert t.risk_cents == 24


def test_pair_drops_unsettled_entry() -> None:
    """An entry with no matching settle is still open → dropped."""
    events = [_entry("A"), _entry("B"), _settle("A", won=True, pnl=70, risk=24)]
    paired = aps.pair_entries_settlements(events)
    assert [t.ticker for t in paired] == ["A"]


def test_pair_drops_orphan_settle() -> None:
    """A settle with no preceding entry is dropped."""
    events = [_settle("X", won=False, pnl=-30, risk=30)]
    paired = aps.pair_entries_settlements(events)
    assert paired == []


# -------------------- summarize --------------------


def test_summarize_empty() -> None:
    s = aps.summarize([])
    assert s["n"] == 0
    assert s["win_rate"] == 0.0
    assert s["cap_weighted"] == 0.0


def test_summarize_aggregates() -> None:
    events = [
        _entry("W", entry_price=20),
        _settle("W", won=True, pnl=78.0, risk=20),
        _entry("L", entry_price=40),
        _settle("L", won=False, pnl=-41.0, risk=40),
    ]
    paired = aps.pair_entries_settlements(events)
    s = aps.summarize(paired)
    assert s["n"] == 2
    assert s["wins"] == 1
    assert s["win_rate"] == 0.5
    assert abs(float(s["pnl_cents"]) - (78.0 - 41.0)) < 1e-9
    assert s["risk_cents"] == 60
    assert abs(float(s["cap_weighted"]) - (37.0 / 60.0)) < 1e-9


# -------------------- _band_label + grouping --------------------


def test_band_label_edge() -> None:
    assert aps._band_label(15.0, aps.EDGE_BANDS) == "[10,20)"
    assert aps._band_label(25.0, aps.EDGE_BANDS) == ">=20"
    assert aps._band_label(5.0, aps.EDGE_BANDS) == "[0,10)"


def test_band_label_sec() -> None:
    assert aps._band_label(450.0, aps.SEC_BANDS) == "5-10 min"
    assert aps._band_label(2400.0, aps.SEC_BANDS) == "30-60 min"
    assert aps._band_label(900.0, aps.SEC_BANDS) == "10-30 min"


def test_group_by_side() -> None:
    events = [
        _entry("A", side="yes"), _settle("A", won=True, pnl=70, risk=24),
        _entry("B", side="no"), _settle("B", won=True, pnl=60, risk=30),
        _entry("C", side="no"), _settle("C", won=False, pnl=-30, risk=30),
    ]
    paired = aps.pair_entries_settlements(events)
    groups = aps._group(paired, lambda t: t.kalshi_side)
    assert groups["yes"].n == 1
    assert groups["no"].n == 2
    assert groups["no"].wins == 1
    assert abs(groups["no"].win_rate - 0.5) < 1e-9


# -------------------- arg parsing --------------------


def test_parse_args_requires_log() -> None:
    import pytest
    with pytest.raises(SystemExit):
        aps._parse_args([])


def test_parse_args_multiple_logs() -> None:
    args = aps._parse_args(["--log", "a.jsonl", "--log", "b.jsonl"])
    assert [str(p) for p in args.log] == ["a.jsonl", "b.jsonl"]


# -------------------- end-to-end main --------------------


def test_main_runs_on_real_file(tmp_path: Path, capsys) -> None:
    p = tmp_path / "session.jsonl"
    rows = [
        _entry("A", side="yes", edge=15.0, sec=500.0, entry_price=20),
        _settle("A", won=True, pnl=78.0, risk=20),
        _entry("B", side="no", edge=-12.0, sec=2400.0, entry_price=30),
        _settle("B", won=False, pnl=-31.0, risk=30),
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    rc = aps.main(["--log", str(p)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Paper session analysis" in out
    assert "settled trades:" in out


def test_main_missing_file_returns_2(tmp_path: Path) -> None:
    rc = aps.main(["--log", str(tmp_path / "nope.jsonl")])
    assert rc == 2
