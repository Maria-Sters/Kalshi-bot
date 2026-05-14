"""Day 5 regression guard for Type 1 strategy decision behavior.

These tests lock down how Type 1 reacts to a fixed set of synthetic
scenarios. Any future change to the gate logic that flips one of these
expectations will fail loudly — at that point either the test is
wrong (the behavior change is intentional) and gets updated, or the
change is wrong and gets reverted.
"""
from __future__ import annotations

from phantom.strategy import (
    EnterLimit,
    NoOp,
    Type1BtcWindowOpen,
    default_btc_suite,
    run_suite,
)
from phantom.strategy.scenarios import _check_expectation


def test_default_btc_suite_has_eight_scenarios() -> None:
    suite = default_btc_suite()
    assert len(suite) == 8


def test_default_suite_against_default_type1_passes_100pct() -> None:
    """The Day 5 acceptance bar: every scenario must match its expectation."""
    suite = default_btc_suite()
    report = run_suite(suite, strategy_factory=Type1BtcWindowOpen)
    assert report.passed == report.total, (
        f"{report.failed} of {report.total} scenarios failed: "
        + ", ".join(
            f"{r.case.name}: {r.detail}"
            for r in report.results
            if not r.matched
        )
    )


def test_default_suite_decision_count_matches_expectation() -> None:
    """Two enter, six skip — locked down."""
    suite = default_btc_suite()
    report = run_suite(suite, strategy_factory=Type1BtcWindowOpen)
    assert report.decisions == 2
    assert report.skips == 6


def test_default_suite_skip_reasons_distribution() -> None:
    """Every skip reason should appear at least once across the suite."""
    suite = default_btc_suite()
    report = run_suite(suite, strategy_factory=Type1BtcWindowOpen)
    reasons = report.skip_reasons()
    # The exact skip reason codes from Day 4's strategy.
    expected_codes = {
        "external_too_close_to_threshold",
        "spread_too_wide",
        "entry_above_cap",
        "external_unhealthy",
        "confidence_below_required_wr",
        "unparseable_ticker",
    }
    assert expected_codes.issubset(set(reasons.keys()))


def test_above_threshold_enters_yes() -> None:
    """The clear-YES scenario must produce a YES buy."""
    suite = default_btc_suite()
    case = next(c for c in suite if c.name == "above_threshold_clear_entry")
    report = run_suite((case,), strategy_factory=Type1BtcWindowOpen)
    r = report.results[0]
    assert r.matched
    assert any(
        isinstance(a, EnterLimit) and a.side == "yes" and a.action == "buy"
        for a in r.actions
    )


def test_below_threshold_enters_no() -> None:
    """The clear-NO scenario must produce a NO buy."""
    suite = default_btc_suite()
    case = next(c for c in suite if c.name == "below_threshold_clear_entry")
    report = run_suite((case,), strategy_factory=Type1BtcWindowOpen)
    r = report.results[0]
    assert r.matched
    assert any(
        isinstance(a, EnterLimit) and a.side == "no" and a.action == "buy"
        for a in r.actions
    )


def test_format_report_includes_pass_rate() -> None:
    """Smoke for the pretty-printer; locks down its presence in stdout."""
    from phantom.strategy import format_report
    suite = default_btc_suite()
    report = run_suite(suite, strategy_factory=Type1BtcWindowOpen)
    text = format_report(report)
    assert "Suite:" in text
    assert "pass_rate" in text
    assert "decisions:" in text
    assert "skips:" in text


def test_skip_check_accepts_partial_substring_match() -> None:
    """A case's `expected_skip_code` matches if it's any substring of the reason."""
    from phantom.strategy.scenarios import ScenarioCase
    from phantom.strategy.view import ExternalSnapshot, MarketView
    case = ScenarioCase(
        name="x",
        view=MarketView(
            market_ticker="KXBTC-26MAY1417-T90000.00",
            yes_bid_cents=None, yes_ask_cents=None,
            window_open_at=0.0, window_close_at=1.0, now=0.0,
            recent_kalshi_ticks=(),
            external=ExternalSnapshot(price=0.0, ts=0.0, recent_prices=()),
            position=None,
        ),
        expectation="skip",
        expected_skip_code="external",
    )
    actions = (NoOp(reason="external_unhealthy:detail"),)
    matched, _ = _check_expectation(case, actions)
    assert matched


def test_run_suite_uses_fresh_strategy_per_case() -> None:
    """State must not leak across cases — each gets its own strategy instance."""
    creations = [0]

    def factory():
        creations[0] += 1
        return Type1BtcWindowOpen()

    suite = default_btc_suite()
    run_suite(suite, strategy_factory=factory)
    assert creations[0] == len(suite)
