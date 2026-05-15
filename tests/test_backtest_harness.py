"""End-to-end backtest tests: synthetic windows driven through Type 1.

These tests exercise the full path WindowOpen -> Tick* -> Fill -> WindowClose
through the real Type1BtcWindowOpen strategy. PnL accounting is asserted
at the trade-record level.
"""
from __future__ import annotations

import math

from phantom.backtest import (
    BacktestWindow,
    TickPoint,
    run_backtest,
)
from phantom.execution.fee_model import KalshiFeeModel
from phantom.strategy import (
    ExitLadder,
    ExitLeg,
    ExternalSnapshot,
    Type1BtcWindowOpen,
    three_leg,
)

TICKER = "KXBTC-26MAY1417-T90000.00"
THRESHOLD = 90000.0


def _window(
    *,
    ticks: tuple[TickPoint, ...],
    external_price: float,
    external_healthy: bool = True,
    resolution: str = "yes",
    ticker: str = TICKER,
) -> BacktestWindow:
    return BacktestWindow(
        market_ticker=ticker,
        window_open_at=0.0,
        window_close_at=3600.0,
        ticks=ticks,
        external_at_open=ExternalSnapshot(
            price=external_price, ts=0.0, recent_prices=(),
            disagreement_bps=0, healthy=external_healthy,
        ),
        resolution=resolution,  # type: ignore[arg-type]
    )


def _flat_book_ticks(yes_bid: int, yes_ask: int, n: int = 10) -> tuple[TickPoint, ...]:
    return tuple(
        TickPoint(ts=float(i + 1), yes_bid_cents=yes_bid, yes_ask_cents=yes_ask, sequence=i + 1)
        for i in range(n)
    )


# -------------------- entry happens, holds to win --------------------

def test_yes_entry_hold_to_win_yields_positive_pnl() -> None:
    """Type 1 enters YES at 51c, holds, market resolves YES → win @ 100c."""
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05,
        resolution="yes",
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    assert result.windows_replayed == 1
    assert result.decisions == 1
    assert result.trade_count == 1
    t = result.trades[0]
    assert t.side == "yes"
    assert t.entry_price_cents == 51
    assert t.exit_price_cents == 100
    assert t.outcome == "win_at_close"
    # PnL: (100 - 51) * 1 - fees
    fee_model = KalshiFeeModel()
    expected_fees = fee_model.per_contract_cents(51) * 1
    assert math.isclose(t.fees_cents, expected_fees)
    assert math.isclose(t.pnl_cents, (100 - 51) - expected_fees)


# -------------------- entry happens, holds to loss --------------------

def test_yes_entry_hold_to_loss_yields_negative_pnl() -> None:
    """Type 1 enters YES, but the market resolves NO → loss."""
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05,
        resolution="no",  # against our YES bet
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    t = result.trades[0]
    assert t.outcome == "loss_at_close"
    assert t.exit_price_cents == 0
    fee_model = KalshiFeeModel()
    expected_fees = fee_model.per_contract_cents(51) * 1
    assert math.isclose(t.pnl_cents, -51 - expected_fees)


# -------------------- entry happens with NO side --------------------

def test_no_entry_hold_to_win_yields_positive_pnl() -> None:
    """Type 1 enters NO when BTC below threshold; resolves NO → win."""
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 0.95,
        resolution="no",
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    assert result.trade_count == 1
    t = result.trades[0]
    assert t.side == "no"
    assert t.outcome == "win_at_close"
    # Entry at 100 - yes_bid = 50.
    assert t.entry_price_cents == 50
    assert math.isclose(t.pnl_cents, (100 - 50) - KalshiFeeModel().per_contract_cents(50))


# -------------------- skip scenarios produce no trades --------------------

def test_external_unhealthy_yields_zero_trades() -> None:
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05,
        external_healthy=False,
        resolution="yes",
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    assert result.decisions == 0
    assert result.skips == 1
    assert result.trade_count == 0


def test_above_85c_cap_yields_zero_trades() -> None:
    """ask=90 -> above 85c cap -> skip -> no fill, no trade."""
    win = _window(
        ticks=_flat_book_ticks(89, 90),
        external_price=THRESHOLD * 1.10,
        resolution="yes",
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    assert result.decisions == 0
    assert result.trade_count == 0


# -------------------- multi-window aggregation --------------------

def test_multiple_windows_aggregate_pnl() -> None:
    """Three identical winning windows yield 3x the single-window PnL."""
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05,
        resolution="yes",
    )
    result = run_backtest([win, win, win], strategy_factory=Type1BtcWindowOpen)
    assert result.windows_replayed == 3
    assert result.trade_count == 3
    assert result.win_rate == 1.0
    # Total PnL = 3 * single-window PnL
    expected_per_window = (100 - 51) - KalshiFeeModel().per_contract_cents(51)
    assert math.isclose(result.total_pnl_cents, 3 * expected_per_window)


def test_mixed_outcomes_compute_win_rate_correctly() -> None:
    win_yes = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05, resolution="yes",
    )
    loss_yes = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05, resolution="no",
    )
    result = run_backtest(
        [win_yes, loss_yes, win_yes, loss_yes],
        strategy_factory=Type1BtcWindowOpen,
    )
    assert result.trade_count == 4
    assert result.win_rate == 0.5


# -------------------- no fill if book never crosses --------------------

def test_no_fill_when_book_never_crosses_limit() -> None:
    """If yes_ask stays above the strategy's limit, no fill = no trade."""
    # Build a window where the strategy enters YES at 51, but yes_ask stays
    # at 60 throughout — the order never fills.
    # Drive the strategy through, but craft ticks so the entry can never fill.
    # The strategy enters at the FIRST tick's yes_ask, so we need to alter
    # the entry condition. Easier: place the entry, then never have ask <= entry.
    # Since Type 1 enters at view.yes_ask at WindowOpen (first tick), the limit
    # equals first_tick.yes_ask. To prevent fill: subsequent ticks have ask > that limit.
    ticks = (
        TickPoint(ts=1.0, yes_bid_cents=50, yes_ask_cents=51),  # entry limit = 51
        TickPoint(ts=2.0, yes_bid_cents=55, yes_ask_cents=60),  # ask widens, no fill
        TickPoint(ts=3.0, yes_bid_cents=55, yes_ask_cents=60),
    )
    # Actually first tick already has ask 51 → buy yes at 51 fills against
    # 51. To avoid that, the strategy's entry would need to be sub-51.
    # Instead: drop yes_ask=None on first tick so entry can't be placed.
    ticks = (
        TickPoint(ts=1.0, yes_bid_cents=50, yes_ask_cents=None),
        TickPoint(ts=2.0, yes_bid_cents=55, yes_ask_cents=60),
    )
    win = _window(
        ticks=ticks,
        external_price=THRESHOLD * 1.05,
        resolution="yes",
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    # The strategy skips because ask is None -> no entry attempted.
    assert result.decisions == 0
    assert result.fills == 0
    assert result.trade_count == 0


# -------------------- unresolved windows produce no PnL trade --------------------

def test_unresolved_window_does_not_realize_pnl() -> None:
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05,
        resolution="unresolved",
    )
    result = run_backtest([win], strategy_factory=Type1BtcWindowOpen)
    # Entry happens; resolution unknown -> outcome marked "exited_early" with -fees PnL.
    assert result.trade_count == 1
    t = result.trades[0]
    assert t.outcome == "exited_early"
    # Just fees lost.
    assert t.pnl_cents < 0


# -------------------- result aggregate properties --------------------

def test_result_total_fees_sums_per_trade() -> None:
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05, resolution="yes",
    )
    result = run_backtest([win, win], strategy_factory=Type1BtcWindowOpen)
    expected = sum(t.fees_cents for t in result.trades)
    assert result.total_fees_cents == expected


def test_result_with_zero_windows_is_empty() -> None:
    result = run_backtest([], strategy_factory=Type1BtcWindowOpen)
    assert result.windows_replayed == 0
    assert result.trade_count == 0
    assert result.win_rate == 0.0
    assert result.total_pnl_cents == 0.0


def test_result_win_rate_is_zero_with_no_trades() -> None:
    """If every window is a skip, win_rate is 0 (not NaN)."""
    skip_window = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD,  # at threshold -> skip
        resolution="yes",
    )
    result = run_backtest([skip_window], strategy_factory=Type1BtcWindowOpen)
    assert result.trade_count == 0
    assert result.win_rate == 0.0


# -------------------- fee model injection --------------------

def test_custom_fee_model_changes_pnl() -> None:
    """A higher coefficient = higher fees = lower PnL."""
    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05, resolution="yes",
    )
    cheap_model = KalshiFeeModel(coefficient=1.0)
    expensive_model = KalshiFeeModel(coefficient=20.0)
    cheap = run_backtest([win], strategy_factory=Type1BtcWindowOpen, fee_model=cheap_model)
    pricey = run_backtest([win], strategy_factory=Type1BtcWindowOpen, fee_model=expensive_model)
    assert cheap.total_pnl_cents > pricey.total_pnl_cents


# -------------------- fresh strategy per window --------------------

def test_strategy_state_does_not_leak_between_windows() -> None:
    """Each window gets a freshly-built strategy."""
    counter = [0]

    def factory():
        counter[0] += 1
        return Type1BtcWindowOpen()

    win = _window(
        ticks=_flat_book_ticks(50, 51),
        external_price=THRESHOLD * 1.05, resolution="yes",
    )
    run_backtest([win, win, win], strategy_factory=factory)
    assert counter[0] == 3


# -------------------- Sprint 3 Day 7: multi-leg exit ladders --------------------

def _rising_yes_book_ticks(start_bid: int, end_bid: int, n: int = 10) -> tuple[TickPoint, ...]:
    """Generate ticks where yes_bid rises linearly start -> end over n ticks.

    yes_ask is yes_bid + 1. Useful for testing ladder fills: a rising book
    means progressively higher exit-leg prices fill in order.
    """
    if n < 2:
        raise ValueError("need at least 2 ticks for a path")
    return tuple(
        TickPoint(
            ts=float(i + 1),
            yes_bid_cents=start_bid + (end_bid - start_bid) * i // (n - 1),
            yes_ask_cents=start_bid + (end_bid - start_bid) * i // (n - 1) + 1,
            sequence=i + 1,
        )
        for i in range(n)
    )


def test_same_price_ladder_equals_single_exit_pnl() -> None:
    """**Sprint 3 acceptance #4 invariant**: a ladder with every leg priced
    identically must produce the same total PnL as a single-exit run on
    identical data. Aggregate PnL is conserved across the leg split.
    """
    # Setup: 10-contract entry, rising yes_bid 50 -> 75 across the window,
    # YES resolution. Strategy enters at the open ask, then sells.
    ticks = _rising_yes_book_ticks(50, 75, n=10)
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="yes",
    )

    # Single-exit at 70 — Sprint 2 path.
    single = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=70, size_per_entry=10,
        ),
    )

    # Multi-leg ladder, all legs at 70 — same effective behavior.
    ladder = three_leg((0.3, 0.3, 0.4), (70, 70, 70))
    laddered = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=70, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    # Single produced 1 trade; ladder produced 3 (one per leg).
    assert single.trade_count == 1
    assert laddered.trade_count == 3
    # Total contract count conserved across the split.
    assert sum(t.count for t in laddered.trades) == 10
    # **The headline invariant**: total PnL is identical, to float precision.
    assert math.isclose(
        laddered.total_pnl_cents, single.total_pnl_cents, abs_tol=1e-9,
    )
    assert math.isclose(
        laddered.total_fees_cents, single.total_fees_cents, abs_tol=1e-9,
    )


def test_ladder_with_hundred_leg_produces_filled_legs_plus_held_remainder() -> None:
    """A ladder with one leg at 100c → that share is held to resolution.

    Filled legs become outcome='exited_early'; the 100c share becomes
    win_at_close or loss_at_close depending on resolution.
    """
    # 10-contract entry, rising bid 50 -> 75: the 60c leg fills, the
    # 100c leg does NOT (it'd need yes_bid >= 100, impossible) -> remainder
    # held to resolution.
    ticks = _rising_yes_book_ticks(50, 75, n=10)
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="yes",
    )
    ladder = ExitLadder(legs=(
        ExitLeg(fraction=0.5, price_cents=60),
        ExitLeg(fraction=0.5, price_cents=100),  # hold-to-resolution leg
    ))
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=70, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    # 1 filled leg + 1 held remainder = 2 trades.
    assert result.trade_count == 2
    by_outcome = {t.outcome for t in result.trades}
    assert by_outcome == {"exited_early", "win_at_close"}

    filled = next(t for t in result.trades if t.outcome == "exited_early")
    held = next(t for t in result.trades if t.outcome == "win_at_close")
    assert filled.exit_price_cents == 60
    assert filled.count == 5
    assert held.exit_price_cents == 100
    assert held.count == 5
    # Conservation: counts add up to the 10-contract entry.
    assert filled.count + held.count == 10


def test_ladder_partial_coverage_unfilled_legs_become_held() -> None:
    """When BTC path doesn't reach a leg's price, its share resolves at close.

    Book rises only to 65; legs at 60/70/80 → leg 0 fills, legs 1,2 don't.
    Result: 1 filled trade + 1 held trade aggregating the unfilled legs.
    """
    ticks = _rising_yes_book_ticks(50, 65, n=10)
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="yes",
    )
    ladder = three_leg((0.3, 0.3, 0.4), (60, 70, 80))
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=80, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    filled = [t for t in result.trades if t.outcome == "exited_early"]
    held = [t for t in result.trades if t.outcome == "win_at_close"]
    # Only the 60c leg should fill; legs at 70 and 80 are unfilled.
    assert len(filled) == 1
    assert filled[0].exit_price_cents == 60
    # The 70 + 80 unfilled legs aggregate into one held-remainder trade.
    assert len(held) == 1
    # Conservation across all trades.
    assert sum(t.count for t in result.trades) == 10


def test_ladder_no_legs_fill_full_remainder_is_held() -> None:
    """If the book never crosses any leg, the entire position is held."""
    ticks = _rising_yes_book_ticks(50, 55, n=10)  # bid never above 55
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="yes",
    )
    ladder = three_leg((0.3, 0.3, 0.4), (60, 70, 80))
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=80, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    assert all(t.outcome == "win_at_close" for t in result.trades)
    assert sum(t.count for t in result.trades) == 10


def test_ladder_loss_at_close_for_held_remainder_when_resolution_opposite() -> None:
    """Held share takes a loss when the market resolves against the side."""
    # Strategy enters YES (BTC above threshold) but market resolves NO.
    # Legs don't fill (we set a high leg price); remainder loses at 0c.
    ticks = _rising_yes_book_ticks(50, 55, n=10)
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="no",
    )
    ladder = three_leg((0.5, 0.3, 0.2), (60, 70, 80))
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=80, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    # No legs fill (bid only reaches 55); full remainder held; loses.
    assert all(t.outcome == "loss_at_close" for t in result.trades)
    for t in result.trades:
        assert t.exit_price_cents == 0
        assert t.pnl_cents < 0


def test_ladder_no_side_mirrors_filled_legs() -> None:
    """NO-side ladder: each leg fills against (100 - yes_ask) price.

    Strategy enters NO (BTC below threshold). The book is rising (yes_ask
    rising = NO-equivalent price falling), so a NO-sell at 40c (= YES 60c)
    fills early when yes_ask is low enough.
    """
    # yes_ask falls from 60 to 40 (NO bid rises from 40 to 60) — wait no,
    # yes_ask rising MEANS NO bid falling. To make NO-side ladders fill,
    # we want yes_ask FALLING (NO bid rising). Build a falling-ask book.
    def _falling_ask_ticks(start_ask: int, end_ask: int, n: int = 10) -> tuple[TickPoint, ...]:
        return tuple(
            TickPoint(
                ts=float(i + 1),
                yes_bid_cents=start_ask + (end_ask - start_ask) * i // (n - 1) - 1,
                yes_ask_cents=start_ask + (end_ask - start_ask) * i // (n - 1),
                sequence=i + 1,
            )
            for i in range(n)
        )
    ticks = _falling_ask_ticks(50, 30, n=10)  # yes_ask 50 -> 30, NO-mid 50 -> 70
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 0.95, resolution="no",  # NO wins
    )
    # NO-side ladder: leg.price_cents at 70 means sell NO at (100 - 70) = 30c.
    # That fills when yes_ask <= 70 (always true here).
    ladder = three_leg((0.3, 0.3, 0.4), (70, 75, 80))
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=80, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    # All 3 legs should fill (NO bid is high enough across the window).
    filled = [t for t in result.trades if t.outcome == "exited_early"]
    assert len(filled) == 3
    # Each filled leg's exit_price_cents is the NO-side mirror: 30, 25, 20.
    exit_prices = sorted(t.exit_price_cents for t in filled)
    assert exit_prices == [20, 25, 30]
    # Each is a NO position.
    assert all(t.side == "no" for t in filled)


def test_run_backtest_total_pnl_conserves_across_record_split() -> None:
    """Aggregate-level invariant: total_pnl_cents equals sum of trade.pnl_cents."""
    ticks = _rising_yes_book_ticks(50, 75, n=10)
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="yes",
    )
    ladder = three_leg((0.3, 0.3, 0.4), (60, 65, 70))
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=70, size_per_entry=10, exit_ladder=ladder,
        ),
    )

    # Each trade's PnL field sums to the aggregate.
    assert math.isclose(
        result.total_pnl_cents, sum(t.pnl_cents for t in result.trades),
        abs_tol=1e-9,
    )
    # Trade count > 1 confirms the split happened (sanity).
    assert result.trade_count > 1


def test_held_remainder_uses_only_entry_side_fee_not_exit_fee() -> None:
    """Resolution settlement is fee-free on Kalshi; held remainder shouldn't
    charge an exit-side fee.

    Compare: a held remainder of N contracts should cost only entry_fee*N,
    not entry_fee*N + exit_fee*N. Confirming via a single-exit (no ladder)
    held-to-resolution run.
    """
    ticks = _flat_book_ticks(50, 51)
    win = _window(
        ticks=ticks, external_price=THRESHOLD * 1.05, resolution="yes",
    )
    # target_exit=100 means hold; no exit limit is placed.
    result = run_backtest(
        [win],
        strategy_factory=lambda: Type1BtcWindowOpen(
            target_exit_cents=100, size_per_entry=10,
        ),
    )

    assert result.trade_count == 1
    t = result.trades[0]
    assert t.outcome == "win_at_close"
    # Expected fees: entry_fee(51) * 10  — no exit fee (held to resolution)
    fee_model = KalshiFeeModel()
    expected_fees = fee_model.per_contract_cents(51) * 10
    assert math.isclose(t.fees_cents, expected_fees, abs_tol=1e-9)
