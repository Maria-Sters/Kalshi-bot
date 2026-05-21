"""Tests for the B-prefix alpha-source gate.

Pure-function gate, so tests are straightforward: feed each input
permutation and assert the decision or skip reason matches.
"""
from __future__ import annotations

import pytest

from phantom.strategy.b_prefix_alpha import (
    DEFAULT_GATE_CONFIG,
    GateConfig,
    GateDecision,
    GateSkip,
    evaluate_gate,
)


def _good_inputs(**overrides: object) -> dict[str, object]:
    """A tick state that passes every gate by default.

    Spot $77,150 inside bin [77,100, 77,300]. With sigma=0.6 and
    sec=500s, the model gives implied ≈ 0.40 (in the [0.1, 0.5] band).
    yes_bid=20, yes_ask=24 → mid=22 cents → edge ≈ +18c → BUY YES.

    sec=500 is well inside the SHORT window [300, 600). Tests that
    override sec to other values exercise the time-to-close gates.
    """
    defaults: dict[str, object] = {
        "yes_bid_cents": 20,
        "yes_ask_cents": 24,
        "spot_usd": 77_150.0,
        "sigma_annualized": 0.6,
        "floor_usd": 77_100.0,
        "cap_usd": 77_300.0,
        "seconds_to_close": 500.0,
    }
    defaults.update(overrides)
    return defaults


# -------------------- happy paths --------------------


def test_passing_gate_buy_yes_returns_decision() -> None:
    """Edge > 0 → BUY YES at the ask."""
    result = evaluate_gate(**_good_inputs())
    assert isinstance(result, GateDecision)
    assert result.side == "buy_yes"
    assert result.entry_price_cents == 24
    assert result.edge_cents > 5.0
    assert 0.1 <= result.implied_prob <= 0.5


def test_passing_gate_sell_yes_returns_decision() -> None:
    """Spot far from bin → low implied → market mid high → edge negative → SELL YES."""
    # Spot at 76,000, bin at [77,100, 77,200] — way OTM, implied very low.
    # We force the implied into the [0.1, 0.5] band by widening the bin.
    # Cleaner: keep narrow bin, use a market mid that's too high.
    result = evaluate_gate(**_good_inputs(
        yes_bid_cents=70, yes_ask_cents=74,  # market thinks 72%; implied 40% → edge -32c
        spot_usd=77_150.0,
    ))
    assert isinstance(result, GateDecision)
    assert result.side == "sell_yes"
    assert result.entry_price_cents == 70  # entry at bid for short
    assert result.edge_cents < -5.0


# -------------------- bid/ask gates --------------------


def test_missing_bid_skips() -> None:
    result = evaluate_gate(**_good_inputs(yes_bid_cents=None))
    assert isinstance(result, GateSkip)
    assert result.reason == "missing_bid_ask"


def test_missing_ask_skips() -> None:
    result = evaluate_gate(**_good_inputs(yes_ask_cents=None))
    assert isinstance(result, GateSkip)
    assert result.reason == "missing_bid_ask"


def test_buy_ask_at_ceiling_skips() -> None:
    """Defensive: edge > 0 AND ask = 100 → can't buy.

    Under default config this path is unreachable (mid ≥ 50 forces
    implied > 0.5 for positive edge, which fails the prob gate first).
    We use a permissive config to exercise the defensive code path.
    """
    permissive = GateConfig(
        implied_prob_lo=0.0, implied_prob_hi=1.0, min_edge_cents=0.5,
    )
    # bid=98, ask=100, mid=99 → if implied ≈ 1.0, edge = 100 - 99 = +1c.
    # Very wide bin + low vol + spot in middle → implied → 1.0.
    result = evaluate_gate(
        yes_bid_cents=98, yes_ask_cents=100,
        spot_usd=77_150.0, sigma_annualized=0.05,
        floor_usd=60_000.0, cap_usd=95_000.0,
        seconds_to_close=500.0,
        config=permissive,
    )
    assert isinstance(result, GateSkip)
    assert result.reason == "buy_ask_at_ceiling"


def test_sell_bid_at_floor_skips() -> None:
    """Defensive: edge < 0 AND bid = 0 → can't short."""
    permissive = GateConfig(
        implied_prob_lo=0.0, implied_prob_hi=1.0, min_edge_cents=0.5,
    )
    # bid=0, ask=2, mid=1 → if implied ≈ 0, edge = 0 - 1 = -1c.
    # Spot far below the bin + low vol → implied → 0.
    result = evaluate_gate(
        yes_bid_cents=0, yes_ask_cents=2,
        spot_usd=70_000.0, sigma_annualized=0.05,
        floor_usd=90_000.0, cap_usd=90_500.0,
        seconds_to_close=500.0,
        config=permissive,
    )
    assert isinstance(result, GateSkip)
    assert result.reason == "sell_bid_at_floor"


# -------------------- edge magnitude gate --------------------


def test_wide_spread_skips() -> None:
    """Day 8 wall-clock finding: an illiquid bin (bid 5 / ask 95) is
    rejected by the spread gate before the meaningless mid can fire a
    negative-EV trade."""
    result = evaluate_gate(**_good_inputs(yes_bid_cents=5, yes_ask_cents=95))
    assert isinstance(result, GateSkip)
    assert result.reason == "spread_too_wide"


def test_spread_exactly_at_cap_passes() -> None:
    """A spread equal to the cap is allowed (only > cap is rejected)."""
    # bid 20, ask 30 → spread 10 == default cap. Should NOT skip on spread.
    result = evaluate_gate(**_good_inputs(yes_bid_cents=20, yes_ask_cents=30))
    if isinstance(result, GateSkip):
        assert result.reason != "spread_too_wide"


def test_custom_max_spread_rejects_tighter() -> None:
    """A stricter max_spread rejects a spread the default would allow."""
    cfg = GateConfig(max_spread_cents=2)
    # Default inputs have bid 20 / ask 24 → spread 4 > 2 → reject.
    result = evaluate_gate(**_good_inputs(), config=cfg)
    assert isinstance(result, GateSkip)
    assert result.reason == "spread_too_wide"


def test_small_edge_skips() -> None:
    """When orderbook closely matches model prediction, |edge| < min."""
    # Construct: mid ≈ implied so edge ≈ 0. Bin centered on spot, very
    # narrow band, market prices at ~40c.
    result = evaluate_gate(**_good_inputs(
        yes_bid_cents=39, yes_ask_cents=41,  # mid=40, implied~40 → edge ~0
    ))
    assert isinstance(result, GateSkip)
    assert result.reason == "edge_too_small"


def test_custom_min_edge_gate_threshold() -> None:
    """A higher min_edge threshold rejects edges that the default would accept."""
    cfg = GateConfig(min_edge_cents=20.0)
    # Default inputs yield ~+18c edge — passes default 5c, fails 20c.
    result = evaluate_gate(**_good_inputs(), config=cfg)
    assert isinstance(result, GateSkip)
    assert result.reason == "edge_too_small"


# -------------------- max-edge cap (Day 8-9 paper finding) --------------------


def test_max_edge_cap_skips_extreme_edge() -> None:
    """|edge| >= max_edge_cents is rejected (model-overshoot cohort)."""
    cfg = GateConfig(max_edge_cents=20.0)
    # bid 70 / ask 74 → mid 72, implied ≈ 0.40 → edge ≈ -32c → |32| >= 20.
    result = evaluate_gate(
        **_good_inputs(yes_bid_cents=70, yes_ask_cents=74), config=cfg,
    )
    assert isinstance(result, GateSkip)
    assert result.reason == "edge_too_large"


def test_max_edge_cap_allows_edge_below_cap() -> None:
    """An edge below the cap still produces a decision."""
    cfg = GateConfig(max_edge_cents=20.0)
    # Default inputs → edge ≈ +18c < 20 → still BUY YES.
    result = evaluate_gate(**_good_inputs(), config=cfg)
    assert isinstance(result, GateDecision)
    assert abs(result.edge_cents) < 20.0


def test_no_max_edge_cap_by_default_allows_extreme_edge() -> None:
    """Default config (no cap) lets a >20c edge through (regression)."""
    result = evaluate_gate(**_good_inputs(yes_bid_cents=70, yes_ask_cents=74))
    assert isinstance(result, GateDecision)
    assert result.side == "sell_yes"
    assert abs(result.edge_cents) >= 20.0


def test_gate_config_rejects_max_edge_below_min_edge() -> None:
    with pytest.raises(ValueError, match="max_edge_cents"):
        GateConfig(min_edge_cents=10.0, max_edge_cents=5.0)
    with pytest.raises(ValueError, match="max_edge_cents"):
        GateConfig(min_edge_cents=10.0, max_edge_cents=10.0)  # must be strictly >


# -------------------- short-band toggle (Day 8-9 paper finding) --------------


def test_disable_short_band_rejects_short_tick() -> None:
    """With the short band off, a 5-10 min tick falls below the only band."""
    cfg = GateConfig(enable_short_band=False)
    result = evaluate_gate(**_good_inputs(seconds_to_close=500), config=cfg)
    assert isinstance(result, GateSkip)
    assert result.reason == "sec_to_close_below_min"


def test_disable_short_band_accepts_long_tick() -> None:
    """With the short band off, a 30-60 min tick is still accepted on time."""
    cfg = GateConfig(enable_short_band=False)
    result = evaluate_gate(**_good_inputs(seconds_to_close=2000), config=cfg)
    # May skip for implied/edge at the longer horizon, but NOT on time.
    if isinstance(result, GateSkip):
        assert result.reason not in (
            "sec_to_close_below_min",
            "sec_to_close_in_dead_zone",
            "sec_to_close_above_max",
        )


def test_disable_short_band_still_rejects_above_max() -> None:
    cfg = GateConfig(enable_short_band=False)
    result = evaluate_gate(**_good_inputs(seconds_to_close=4000), config=cfg)
    assert isinstance(result, GateSkip)
    assert result.reason == "sec_to_close_above_max"


def test_short_band_enabled_by_default_accepts_short_tick() -> None:
    """Regression: default config still trades the 5-10 min band."""
    result = evaluate_gate(**_good_inputs())  # sec=500, short band
    assert isinstance(result, GateDecision)


# -------------------- time-to-close gates --------------------


def test_below_min_sec_skips() -> None:
    """<300s → stale-quote zone."""
    result = evaluate_gate(**_good_inputs(seconds_to_close=120))
    assert isinstance(result, GateSkip)
    assert result.reason == "sec_to_close_below_min"


def test_in_dead_zone_skips() -> None:
    """10-30 min → mean-reversion regime where model fails."""
    result = evaluate_gate(**_good_inputs(seconds_to_close=900))  # 15 min
    assert isinstance(result, GateSkip)
    assert result.reason == "sec_to_close_in_dead_zone"


def test_above_max_sec_skips() -> None:
    """>60 min → out of analyzed range."""
    result = evaluate_gate(**_good_inputs(seconds_to_close=4000))  # 67 min
    assert isinstance(result, GateSkip)
    assert result.reason == "sec_to_close_above_max"


def test_short_window_boundary_at_5_min_passes() -> None:
    """sec = 300s is the inclusive lower bound of the short window."""
    result = evaluate_gate(**_good_inputs(seconds_to_close=300))
    # Could pass (decision) or skip for other reasons; verify NOT
    # "sec_to_close_below_min".
    if isinstance(result, GateSkip):
        assert result.reason != "sec_to_close_below_min"
    else:
        assert isinstance(result, GateDecision)


def test_long_window_at_45_min_passes() -> None:
    """sec = 2700s (45 min) is inside the long window."""
    # At 45 min, implied may shift — verify gate doesn't reject on time alone.
    result = evaluate_gate(**_good_inputs(seconds_to_close=2700))
    if isinstance(result, GateSkip):
        assert result.reason not in (
            "sec_to_close_below_min",
            "sec_to_close_in_dead_zone",
            "sec_to_close_above_max",
        )


# -------------------- implied-prob gate --------------------


def test_implied_too_low_skips() -> None:
    """Spot far from bin → implied << 0.1 → skip."""
    result = evaluate_gate(**_good_inputs(
        spot_usd=70_000.0,  # bin is at 77,100-77,200 — way OTM
    ))
    assert isinstance(result, GateSkip)
    assert result.reason == "implied_too_low"


def test_implied_too_high_skips() -> None:
    """Spot deep in bin + low vol + short horizon → implied > 0.5 → skip."""
    result = evaluate_gate(**_good_inputs(
        spot_usd=77_150.0,
        sigma_annualized=0.2,           # low vol
        seconds_to_close=300,           # short horizon
        floor_usd=77_000.0, cap_usd=77_500.0,  # wider bin → high implied
    ))
    assert isinstance(result, GateSkip)
    assert result.reason == "implied_too_high"


def test_custom_implied_band() -> None:
    """A wider implied band accepts ticks the default would reject."""
    cfg = GateConfig(implied_prob_lo=0.0, implied_prob_hi=1.0)
    # Use inputs that would normally fail the 0.5 ceiling but with
    # widened range should pass the prob gate.
    result = evaluate_gate(**_good_inputs(
        spot_usd=77_150.0, sigma_annualized=0.2,
        seconds_to_close=300,
        floor_usd=77_000.0, cap_usd=77_500.0,
    ), config=cfg)
    # Now the prob gate is open; result is either a decision or fails
    # a different gate (e.g., edge_too_small). Not implied_too_high.
    if isinstance(result, GateSkip):
        assert result.reason not in ("implied_too_low", "implied_too_high")


# -------------------- degenerate inputs --------------------


def test_degenerate_bin_skips() -> None:
    """cap <= floor → unactionable bin."""
    result = evaluate_gate(**_good_inputs(
        floor_usd=77_100.0, cap_usd=77_100.0,  # collapsed bin
    ))
    assert isinstance(result, GateSkip)
    assert result.reason == "degenerate_bin"


def test_zero_sigma_skips() -> None:
    """Zero vol → deterministic settlement; model assumes sigma > 0."""
    result = evaluate_gate(**_good_inputs(sigma_annualized=0.0))
    assert isinstance(result, GateSkip)
    assert result.reason == "degenerate_market_state"


def test_negative_spot_skips() -> None:
    result = evaluate_gate(**_good_inputs(spot_usd=-1.0))
    assert isinstance(result, GateSkip)
    assert result.reason == "degenerate_market_state"


# -------------------- GateConfig validation --------------------


def test_gate_config_rejects_invalid_edge() -> None:
    with pytest.raises(ValueError, match="min_edge_cents"):
        GateConfig(min_edge_cents=0)
    with pytest.raises(ValueError, match="min_edge_cents"):
        GateConfig(min_edge_cents=-1)


def test_gate_config_rejects_invalid_implied_range() -> None:
    with pytest.raises(ValueError, match="implied_prob"):
        GateConfig(implied_prob_lo=0.6, implied_prob_hi=0.5)
    with pytest.raises(ValueError, match="implied_prob"):
        GateConfig(implied_prob_lo=-0.1, implied_prob_hi=0.5)
    with pytest.raises(ValueError, match="implied_prob"):
        GateConfig(implied_prob_lo=0.5, implied_prob_hi=1.5)


def test_gate_config_rejects_overlapping_windows() -> None:
    with pytest.raises(ValueError, match=r"(short|long|overlap)"):
        GateConfig(
            sec_to_close_short_lo=300, sec_to_close_short_hi=2000,
            sec_to_close_long_lo=1800, sec_to_close_long_hi=3600,
        )


def test_gate_config_rejects_inverted_short_window() -> None:
    with pytest.raises(ValueError, match="short"):
        GateConfig(
            sec_to_close_short_lo=600, sec_to_close_short_hi=300,
        )


def test_gate_config_rejects_invalid_max_spread() -> None:
    with pytest.raises(ValueError, match="max_spread_cents"):
        GateConfig(max_spread_cents=0)


# -------------------- DEFAULT_GATE_CONFIG --------------------


def test_default_config_matches_handoff_guards() -> None:
    """Sanity: the defaults must reflect the refined HANDOFF guards."""
    cfg = DEFAULT_GATE_CONFIG
    assert cfg.min_edge_cents == 5.0
    assert cfg.sec_to_close_short_lo == 300.0
    assert cfg.sec_to_close_short_hi == 600.0
    assert cfg.sec_to_close_long_lo == 1800.0
    assert cfg.sec_to_close_long_hi == 3600.0
    assert cfg.implied_prob_lo == 0.1
    assert cfg.implied_prob_hi == 0.5
    assert cfg.max_spread_cents == 10
    assert cfg.max_edge_cents is None      # no cap by default (live unchanged)
    assert cfg.enable_short_band is True   # dual-band by default


# -------------------- Skip reason coverage --------------------


def test_all_skip_reasons_are_documented_in_constant() -> None:
    """Every reason code emitted by evaluate_gate must appear in
    SKIP_REASONS. This prevents typos in a reason string from causing
    silent missing diagnostics downstream."""
    from phantom.strategy.b_prefix_alpha import SKIP_REASONS

    # Drive every possible skip path and collect the reasons.
    seen = set()

    def collect(result: GateDecision | GateSkip) -> None:
        if isinstance(result, GateSkip):
            seen.add(result.reason)

    collect(evaluate_gate(**_good_inputs(yes_bid_cents=None)))
    collect(evaluate_gate(**_good_inputs(yes_ask_cents=None)))
    collect(evaluate_gate(**_good_inputs(seconds_to_close=120)))
    collect(evaluate_gate(**_good_inputs(seconds_to_close=900)))
    collect(evaluate_gate(**_good_inputs(seconds_to_close=4000)))
    collect(evaluate_gate(**_good_inputs(spot_usd=70_000.0)))
    collect(evaluate_gate(**_good_inputs(
        spot_usd=77_150.0, sigma_annualized=0.2,
        seconds_to_close=300,
        floor_usd=77_000.0, cap_usd=77_500.0,
    )))
    collect(evaluate_gate(**_good_inputs(yes_bid_cents=39, yes_ask_cents=41)))
    collect(evaluate_gate(**_good_inputs(
        floor_usd=77_100.0, cap_usd=77_100.0,
    )))
    collect(evaluate_gate(**_good_inputs(sigma_annualized=0.0)))

    # Every reason we hit must be in the documented set.
    unknown = seen - set(SKIP_REASONS)
    assert not unknown, f"undocumented skip reasons: {unknown}"
