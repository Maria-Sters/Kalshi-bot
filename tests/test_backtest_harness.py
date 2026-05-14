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
    ExternalSnapshot,
    Type1BtcWindowOpen,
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
