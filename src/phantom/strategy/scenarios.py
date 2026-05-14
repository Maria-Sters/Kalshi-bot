"""Synthetic scenario harness for strategy decisions.

Day 5 mid-sprint check: drive a strategy through a fixed set of
hand-crafted scenarios spanning the decision space, then verify
expected outcomes. The same harness becomes a regression guard — once
Day 4's gate logic passes these scenarios, future refactors must
preserve the behavior or explicitly update the suite.

This module is contract-test-safe: no asyncio, no kalshi.*, no
network. Just dataclasses + pure functions over the Strategy
interface.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from phantom.strategy.actions import Action, EnterLimit, NoOp
from phantom.strategy.base import Strategy
from phantom.strategy.events import WindowClose, WindowOpen
from phantom.strategy.view import ExternalSnapshot, MarketView

Expectation = Literal["enter", "skip"]


@dataclass(frozen=True, slots=True)
class ScenarioCase:
    """One synthetic (WindowOpen + MarketView) test case.

    `expected_skip_code` is the substring expected in the NoOp's reason
    field when `expectation="skip"`. For `expectation="enter"`,
    `expected_side` is the side we expect the strategy to bet on.
    """
    name: str
    view: MarketView
    expectation: Expectation
    expected_skip_code: str | None = None
    expected_side: Literal["yes", "no"] | None = None


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    """Outcome of running one scenario through a strategy."""
    case: ScenarioCase
    actions: tuple[Action, ...]
    matched: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ScenarioReport:
    """Aggregate report over a whole suite run."""
    results: tuple[ScenarioResult, ...] = field(default_factory=tuple)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.matched)

    @property
    def failed(self) -> int:
        return self.total - self.passed

    @property
    def pass_rate(self) -> float:
        if not self.results:
            return 0.0
        return self.passed / self.total

    @property
    def decisions(self) -> int:
        """Number of cases where the strategy emitted an EnterLimit."""
        return sum(
            1 for r in self.results
            if any(isinstance(a, EnterLimit) for a in r.actions)
        )

    @property
    def skips(self) -> int:
        """Number of cases where the strategy emitted a NoOp."""
        return sum(
            1 for r in self.results
            if any(isinstance(a, NoOp) for a in r.actions)
        )

    def skip_reasons(self) -> dict[str, int]:
        """Histogram of NoOp reason prefixes (`code:detail` -> count by code)."""
        counts: dict[str, int] = {}
        for r in self.results:
            for a in r.actions:
                if isinstance(a, NoOp):
                    code = a.reason.split(":", 1)[0]
                    counts[code] = counts.get(code, 0) + 1
        return counts


def _check_expectation(case: ScenarioCase, actions: tuple[Action, ...]) -> tuple[bool, str]:
    """Verify a strategy's actions match the case's expectation.

    Returns (matched, detail). detail explains a mismatch when matched=False.
    """
    if case.expectation == "enter":
        enters = [a for a in actions if isinstance(a, EnterLimit) and a.action == "buy"]
        if not enters:
            return False, "expected an EnterLimit(action=buy) but got none"
        if len(enters) > 1:
            return False, f"expected one EnterLimit but got {len(enters)}"
        e = enters[0]
        if case.expected_side is not None and e.side != case.expected_side:
            return False, f"expected side={case.expected_side} but got {e.side}"
        return True, f"entered {e.side} at {e.price_cents}c"
    # expectation == "skip"
    noops = [a for a in actions if isinstance(a, NoOp)]
    if not noops:
        return False, "expected a NoOp skip but got none"
    if case.expected_skip_code is not None:
        reasons = [n.reason for n in noops]
        if not any(case.expected_skip_code in r for r in reasons):
            return False, (
                f"expected skip reason containing {case.expected_skip_code!r} "
                f"but got {reasons!r}"
            )
        return True, f"skipped: {noops[0].reason}"
    return True, f"skipped: {noops[0].reason}"


def run_suite(
    suite: tuple[ScenarioCase, ...],
    *,
    strategy_factory: callable,
) -> ScenarioReport:
    """Run every case through a freshly-built strategy and return the report.

    `strategy_factory` is a callable returning a new `Strategy` instance.
    Each case gets its own strategy so per-case state doesn't leak.
    Around each scenario we issue WindowOpen + WindowClose so the
    strategy sees a complete window lifecycle.
    """
    results: list[ScenarioResult] = []
    for case in suite:
        strat: Strategy = strategy_factory()
        view = case.view
        # Fire WindowOpen, capture actions. Then close the window so the
        # strategy's internal state resets between scenarios.
        actions = strat.on_event(
            WindowOpen(
                market_ticker=view.market_ticker,
                window_open_at=view.window_open_at,
                window_close_at=view.window_close_at,
            ),
            view,
        )
        # WindowClose for state cleanliness (Type 1 clears _position here).
        strat.on_event(
            WindowClose(market_ticker=view.market_ticker, closed_at=view.window_close_at),
            view,
        )
        matched, detail = _check_expectation(case, actions)
        results.append(ScenarioResult(
            case=case, actions=actions, matched=matched, detail=detail,
        ))
    return ScenarioReport(results=tuple(results))


# ---- the default BTC suite ----

_DEFAULT_TICKER = "KXBTC-26MAY1417-T90000.00"
_DEFAULT_THRESHOLD = 90_000.0


def _btc_view(
    *,
    yes_bid: int | None,
    yes_ask: int | None,
    external_price: float,
    external_healthy: bool = True,
    ticker: str = _DEFAULT_TICKER,
) -> MarketView:
    return MarketView(
        market_ticker=ticker,
        yes_bid_cents=yes_bid,
        yes_ask_cents=yes_ask,
        window_open_at=0.0,
        window_close_at=3600.0,
        now=0.0,
        recent_kalshi_ticks=(),
        external=ExternalSnapshot(
            price=external_price, ts=0.0, recent_prices=(),
            disagreement_bps=0, healthy=external_healthy,
        ),
        position=None,
    )


def default_btc_suite() -> tuple[ScenarioCase, ...]:
    """Eight scenarios spanning the Type 1 BTC decision space.

    Designed against the default `Type1BtcWindowOpen()` configuration.
    Tuning the strategy parameters may flip some skip/enter expectations
    — when that happens, build a custom suite for the new config.
    """
    th = _DEFAULT_THRESHOLD
    return (
        # 1. Clear YES — BTC well above threshold, narrow spread, low entry.
        ScenarioCase(
            name="above_threshold_clear_entry",
            view=_btc_view(yes_bid=50, yes_ask=51, external_price=th * 1.05),
            expectation="enter",
            expected_side="yes",
        ),
        # 2. Clear NO — BTC well below threshold, narrow spread, low entry.
        ScenarioCase(
            name="below_threshold_clear_entry",
            view=_btc_view(yes_bid=50, yes_ask=51, external_price=th * 0.95),
            expectation="enter",
            expected_side="no",
        ),
        # 3. Coinflip — BTC within 0.5% buffer.
        ScenarioCase(
            name="near_threshold_coinflip",
            view=_btc_view(yes_bid=49, yes_ask=51, external_price=th * 1.001),
            expectation="skip",
            expected_skip_code="external_too_close_to_threshold",
        ),
        # 4. Spread too wide.
        ScenarioCase(
            name="spread_too_wide",
            view=_btc_view(yes_bid=40, yes_ask=60, external_price=th * 1.05),
            expectation="skip",
            expected_skip_code="spread_too_wide",
        ),
        # 5. Entry above 85c cap.
        ScenarioCase(
            name="entry_above_85c_cap",
            view=_btc_view(yes_bid=89, yes_ask=90, external_price=th * 1.10),
            expectation="skip",
            expected_skip_code="entry_above_cap",
        ),
        # 6. External feed unhealthy.
        ScenarioCase(
            name="external_unhealthy",
            view=_btc_view(yes_bid=50, yes_ask=51, external_price=th * 1.05,
                          external_healthy=False),
            expectation="skip",
            expected_skip_code="external_unhealthy",
        ),
        # 7. Low confidence vs required WR.
        # Margin 1% -> confidence 0.60; entry 70c, target 100, fee 4 -> required ~0.73. Skip.
        ScenarioCase(
            name="confidence_below_required",
            view=_btc_view(yes_bid=69, yes_ask=70, external_price=th * 1.01),
            expectation="skip",
            expected_skip_code="confidence_below_required_wr",
        ),
        # 8. Unparseable ticker.
        ScenarioCase(
            name="unparseable_ticker",
            view=_btc_view(yes_bid=50, yes_ask=51, external_price=th * 1.05,
                          ticker="NOT-A-BTC-TICKER"),
            expectation="skip",
            expected_skip_code="unparseable_ticker",
        ),
    )


def format_report(report: ScenarioReport) -> str:
    """Pretty-print a ScenarioReport as a markdown-ish table for stdout/journals."""
    lines: list[str] = []
    lines.append("=" * 76)
    lines.append(
        f"  Suite: {report.total} cases  "
        f"|  passed {report.passed}  failed {report.failed}  "
        f"|  pass_rate {report.pass_rate:.0%}"
    )
    lines.append("=" * 76)
    lines.append(f"  {'name':<36} {'expect':<7} {'matched':<8}  detail")
    lines.append("-" * 76)
    for r in report.results:
        mark = "OK" if r.matched else "FAIL"
        lines.append(
            f"  {r.case.name:<36} {r.case.expectation:<7} {mark:<8}  {r.detail}"
        )
    lines.append("-" * 76)
    lines.append(
        f"  decisions: {report.decisions}    skips: {report.skips}"
    )
    if report.skips:
        lines.append("  skip reasons:")
        for code, count in sorted(report.skip_reasons().items()):
            lines.append(f"    {code:<32} {count:>4}")
    lines.append("=" * 76)
    return "\n".join(lines)
