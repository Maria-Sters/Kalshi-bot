"""Tests for scripts/paper_trade_b_prefix.py pure helpers.

The async network loop (`run_paper`, `_scan_once`, `_settle_due`) is
operator-validated against the live Kalshi + Binance APIs. These tests
cover the deterministic, network-free helpers: orderbook parsing,
close-time decoding, gate-input conversion, and JSONL serialization.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from phantom.live.paper_book import PaperFill

# Load the script as a module so its top-level functions are importable.
_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "paper_trade_b_prefix", _HERE / "scripts" / "paper_trade_b_prefix.py",
)
assert _SPEC is not None and _SPEC.loader is not None
ptbp = importlib.util.module_from_spec(_SPEC)
sys.modules["paper_trade_b_prefix"] = ptbp
_SPEC.loader.exec_module(ptbp)


# -------------------- _ob_to_best --------------------


def test_ob_to_best_extracts_best_levels() -> None:
    ob = {
        "yes_dollars": [[0.20, 100], [0.18, 50]],   # best yes bid = 0.20
        "no_dollars": [[0.76, 100], [0.74, 30]],     # best no bid = 0.76
    }
    yes_bid, yes_ask = ptbp._ob_to_best(ob)
    assert yes_bid == 0.20
    # yes_ask = 1 - best_no_bid = 1 - 0.76 = 0.24
    assert abs(yes_ask - 0.24) < 1e-9


def test_ob_to_best_handles_empty_sides() -> None:
    assert ptbp._ob_to_best({}) == (None, None)
    assert ptbp._ob_to_best({"yes_dollars": [], "no_dollars": []}) == (None, None)


def test_ob_to_best_skips_malformed_entries() -> None:
    ob = {
        "yes_dollars": [["bad"], [0.30, 10], None, [0.25]],
        "no_dollars": [[0.60, 5]],
    }
    yes_bid, yes_ask = ptbp._ob_to_best(ob)
    assert yes_bid == 0.30
    assert abs(yes_ask - 0.40) < 1e-9


# -------------------- _close_time_to_ms --------------------


def test_close_time_to_ms_parses_z_suffix() -> None:
    ms = ptbp._close_time_to_ms("2026-05-18T21:00:00Z")
    assert ms == int(datetime(2026, 5, 18, 21, tzinfo=UTC).timestamp() * 1000)


def test_close_time_to_ms_parses_offset() -> None:
    ms = ptbp._close_time_to_ms("2026-05-18T21:00:00+00:00")
    assert ms == int(datetime(2026, 5, 18, 21, tzinfo=UTC).timestamp() * 1000)


def test_close_time_to_ms_rejects_garbage() -> None:
    assert ptbp._close_time_to_ms("not-a-time") is None
    assert ptbp._close_time_to_ms("") is None


# -------------------- _gate_inputs_from_orderbook --------------------


def test_gate_inputs_converts_dollars_to_cents() -> None:
    ob = {
        "yes_dollars": [[0.20, 100]],
        "no_dollars": [[0.76, 100]],
    }
    yes_bid, yes_ask = ptbp._gate_inputs_from_orderbook(ob)
    assert yes_bid == 20
    assert yes_ask == 24  # round((1 - 0.76) * 100) = 24


def test_gate_inputs_none_when_empty() -> None:
    yes_bid, yes_ask = ptbp._gate_inputs_from_orderbook({})
    assert yes_bid is None
    assert yes_ask is None


# -------------------- JSONL serialization --------------------


def _sample_fill() -> PaperFill:
    return PaperFill(
        ticker="KXBTC-26MAY1821-B77150",
        gate_side="buy_yes",
        kalshi_side="yes",
        entry_price_cents=24,
        count=1,
        edge_cents=18.5,
        implied_prob=0.42,
        spot_usd=77_150.0,
        sigma_annualized=0.57,
        seconds_to_close=500.0,
        floor_usd=77_100.0,
        cap_usd=77_300.0,
        entered_at_ms=1_700_000_000_000,
        close_ms=1_700_000_500_000,
    )


def test_fill_to_dict_round_trips_via_json() -> None:
    d = ptbp._fill_to_dict(_sample_fill())
    # All values must be JSON-serializable.
    encoded = json.dumps(d)
    decoded = json.loads(encoded)
    assert decoded["ticker"] == "KXBTC-26MAY1821-B77150"
    assert decoded["kalshi_side"] == "yes"
    assert decoded["entry_price_cents"] == 24


def test_append_jsonl_writes_and_creates_dir(tmp_path: Path) -> None:
    out = tmp_path / "nested" / "trades.jsonl"
    ptbp._append_jsonl(out, {"event": "entry", "ticker": "X"})
    ptbp._append_jsonl(out, {"event": "settle", "ticker": "X"})
    assert out.is_file()
    lines = out.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["event"] == "entry"
    assert json.loads(lines[1])["event"] == "settle"


def test_append_jsonl_none_path_is_noop() -> None:
    # Should not raise when path is None.
    ptbp._append_jsonl(None, {"event": "entry"})


# -------------------- arg parsing --------------------


def test_parse_args_defaults_match_sweep_optimum() -> None:
    args = ptbp._parse_args([])
    assert args.series == "KXBTC"
    assert args.min_edge_cents == 10.0   # sensitivity-sweep optimum
    assert args.implied_prob_lo == 0.1
    assert args.implied_prob_hi == 0.5
    assert args.max_spread_cents == 10   # wide-spread guard (Day 8 finding)
    assert args.duration == 0.0
    assert args.poll_interval == 30.0
    assert args.disable_short_band is False  # dual-band default (live unchanged)


def test_parse_args_overrides() -> None:
    args = ptbp._parse_args([
        "--duration", "7200", "--poll-interval", "60",
        "--min-edge-cents", "8", "--size", "5",
    ])
    assert args.duration == 7200.0
    assert args.poll_interval == 60.0
    assert args.min_edge_cents == 8.0
    assert args.size == 5


def test_parse_args_disable_short_band() -> None:
    # Default off so an un-flagged launch matches the active dual-band runs.
    assert ptbp._parse_args([]).disable_short_band is False
    assert ptbp._parse_args(["--disable-short-band"]).disable_short_band is True


def test_parse_args_settle_source_default_proxy() -> None:
    args = ptbp._parse_args([])
    assert args.settle_source == "proxy"


def test_parse_args_settle_source_kalshi() -> None:
    args = ptbp._parse_args(["--settle-source", "kalshi"])
    assert args.settle_source == "kalshi"


def test_parse_args_settle_source_brti() -> None:
    args = ptbp._parse_args(["--settle-source", "brti"])
    assert args.settle_source == "brti"
    assert args.brti_min_ticks == 30  # BRTI_DEFAULT_MIN_TICKS
    # No --brti-db: the runner streams BRTI in-process (no DuckDB).
    assert not hasattr(args, "brti_db")


def test_parse_args_brti_overrides() -> None:
    args = ptbp._parse_args([
        "--settle-source", "brti", "--brti-min-ticks", "45",
    ])
    assert args.brti_min_ticks == 45


def test_parse_args_settle_source_rejects_invalid() -> None:
    import pytest
    with pytest.raises(SystemExit):
        ptbp._parse_args(["--settle-source", "bogus"])


# -------------------- _BrtiBuffer --------------------


def test_brti_buffer_add_and_recent() -> None:
    buf = ptbp._BrtiBuffer()
    buf.add(1_000, 77_000.0)
    buf.add(2_000, 77_010.0)
    assert len(buf) == 2
    assert buf.recent() == [(1_000, 77_000.0), (2_000, 77_010.0)]


def test_brti_buffer_prunes_old_ticks() -> None:
    """Ticks older than max_age (relative to the newest) are dropped."""
    buf = ptbp._BrtiBuffer(max_age_ms=60_000)  # keep 60s
    base = 1_700_000_000_000
    # Add ticks spanning 120s; only the last 60s should remain.
    for i in range(120):
        buf.add(base + i * 1000, 77_000.0 + i)
    times = [t for t, _ in buf.recent()]
    newest = times[-1]
    assert all(t >= newest - 60_000 for t in times)
    # Oldest retained tick is within 60s of newest.
    assert times[0] >= newest - 60_000


# -------------------- _resolve_outcome brti path (in-memory buffer) --------


def test_resolve_outcome_brti_settles_from_buffer() -> None:
    """In brti mode, the in-process buffer's 60s window resolves the bin."""
    import asyncio

    from phantom.live.paper_book import PaperFill

    close_ms = 1_700_000_060_000
    buf = ptbp._BrtiBuffer()
    # 60 ticks averaging 76958.22 in the final 60s → inside [76750, 76999.99).
    for i in range(60):
        buf.add(close_ms - i * 1000, 76_958.22)
    fill = PaperFill(
        ticker="KXBTC-26MAY1917-B76875", gate_side="buy_yes", kalshi_side="yes",
        entry_price_cents=20, count=1, edge_cents=15.0, implied_prob=0.4,
        spot_usd=76_900.0, sigma_annualized=0.5, seconds_to_close=500.0,
        floor_usd=76_750.0, cap_usd=76_999.99,
        entered_at_ms=close_ms - 500_000, close_ms=close_ms,
    )
    # rest/client unused on the brti happy path → pass None.
    outcome = asyncio.run(ptbp._resolve_outcome(
        None, None, fill, settle_source="brti", allow_proxy=False,
        brti_buffer=buf, brti_min_ticks=30,
    ))
    assert outcome == (True, "brti")  # 76958.22 in bin → YES, source brti


def test_resolve_outcome_brti_empty_buffer_no_proxy_returns_none() -> None:
    """brti mode with an empty buffer + not final pass → leave open (None)."""
    import asyncio

    from phantom.live.paper_book import PaperFill

    fill = PaperFill(
        ticker="X", gate_side="buy_yes", kalshi_side="yes",
        entry_price_cents=20, count=1, edge_cents=15.0, implied_prob=0.4,
        spot_usd=76_900.0, sigma_annualized=0.5, seconds_to_close=500.0,
        floor_usd=76_750.0, cap_usd=76_999.99,
        entered_at_ms=0, close_ms=1_700_000_060_000,
    )
    outcome = asyncio.run(ptbp._resolve_outcome(
        None, None, fill, settle_source="brti", allow_proxy=False,
        brti_buffer=ptbp._BrtiBuffer(), brti_min_ticks=30,
    ))
    assert outcome is None  # buffer empty → not settleable yet, retry


# -------------------- _parse_market_result --------------------


def test_parse_market_result_finalized_yes() -> None:
    raw = {"market": {"status": "finalized", "result": "yes"}}
    assert ptbp._parse_market_result(raw) is True


def test_parse_market_result_finalized_no() -> None:
    raw = {"market": {"status": "finalized", "result": "no"}}
    assert ptbp._parse_market_result(raw) is False


def test_parse_market_result_not_finalized_returns_none() -> None:
    # Active market — not settled yet.
    raw = {"market": {"status": "active", "result": ""}}
    assert ptbp._parse_market_result(raw) is None
    # Settling but not finalized.
    raw2 = {"market": {"status": "settled", "result": "yes"}}
    assert ptbp._parse_market_result(raw2) is None


def test_parse_market_result_finalized_empty_result_returns_none() -> None:
    raw = {"market": {"status": "finalized", "result": ""}}
    assert ptbp._parse_market_result(raw) is None


def test_parse_market_result_missing_market_returns_none() -> None:
    assert ptbp._parse_market_result({}) is None
    assert ptbp._parse_market_result({"market": None}) is None
    assert ptbp._parse_market_result({"market": "nope"}) is None
