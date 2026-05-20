"""Tests for the paper-trading position book (B-prefix alpha runner)."""
from __future__ import annotations

from phantom.execution.fee_model import KalshiFeeModel
from phantom.live.paper_book import PaperBook, PaperFill, _RunnerCounters


def _fill(
    *,
    ticker: str = "KXBTC-26MAY1810-B77150",
    gate_side: str = "buy_yes",
    kalshi_side: str = "yes",
    entry_price_cents: int = 24,
    count: int = 1,
) -> PaperFill:
    return PaperFill(
        ticker=ticker,
        gate_side=gate_side,  # type: ignore[arg-type]
        kalshi_side=kalshi_side,  # type: ignore[arg-type]
        entry_price_cents=entry_price_cents,
        count=count,
        edge_cents=18.0,
        implied_prob=0.42,
        spot_usd=77_150.0,
        sigma_annualized=0.57,
        seconds_to_close=500.0,
        floor_usd=77_100.0,
        cap_usd=77_300.0,
        entered_at_ms=1_700_000_000_000,
        close_ms=1_700_000_500_000,
    )


# -------------------- record_fill / one-trade-per-bin --------------------


def test_record_fill_first_time_succeeds() -> None:
    book = PaperBook()
    assert book.record_fill(_fill()) is True
    assert book.has_position("KXBTC-26MAY1810-B77150")
    assert book.open_count == 1


def test_record_fill_duplicate_bin_rejected() -> None:
    book = PaperBook()
    assert book.record_fill(_fill()) is True
    # Second fill on the same ticker → rejected.
    assert book.record_fill(_fill(entry_price_cents=30)) is False
    assert book.open_count == 1


def test_record_fill_after_settle_rejected() -> None:
    """A bin that already settled this session can't be re-entered."""
    book = PaperBook()
    book.record_fill(_fill())
    book.settle("KXBTC-26MAY1810-B77150", settled_yes=True)
    # Already settled → re-entry rejected.
    assert book.record_fill(_fill()) is False


def test_distinct_bins_both_recorded() -> None:
    book = PaperBook()
    assert book.record_fill(_fill(ticker="A")) is True
    assert book.record_fill(_fill(ticker="B")) is True
    assert book.open_count == 2


# -------------------- settlement PnL: BUY YES --------------------


def test_buy_yes_wins_when_settles_yes() -> None:
    book = PaperBook()
    book.record_fill(_fill(kalshi_side="yes", entry_price_cents=24))
    trade = book.settle("KXBTC-26MAY1810-B77150", settled_yes=True)
    assert trade is not None
    assert trade.won is True
    # Paid 24c, redeem 100c, fee = 7*0.24*0.76 ≈ 1.28c.
    expected_fee = KalshiFeeModel().per_contract_cents(24)
    assert abs(trade.fee_cents - expected_fee) < 1e-9
    assert abs(trade.pnl_cents - (100 - 24 - expected_fee)) < 1e-9
    assert trade.risk_cents == 24


def test_buy_yes_loses_when_settles_no() -> None:
    book = PaperBook()
    book.record_fill(_fill(kalshi_side="yes", entry_price_cents=24))
    trade = book.settle("KXBTC-26MAY1810-B77150", settled_yes=False)
    assert trade is not None
    assert trade.won is False
    expected_fee = KalshiFeeModel().per_contract_cents(24)
    # Paid 24c, redeem 0, lose entry + fee.
    assert abs(trade.pnl_cents - (0 - 24 - expected_fee)) < 1e-9


# -------------------- settlement PnL: SELL YES (= buy NO) --------------------


def test_sell_yes_wins_when_settles_no() -> None:
    """sell_yes is a NO position: wins if the bin settles NO."""
    book = PaperBook()
    # SELL YES at bid 70 → BUY NO at 30.
    book.record_fill(_fill(
        gate_side="sell_yes", kalshi_side="no", entry_price_cents=30,
    ))
    trade = book.settle("KXBTC-26MAY1810-B77150", settled_yes=False)
    assert trade is not None
    assert trade.won is True
    expected_fee = KalshiFeeModel().per_contract_cents(30)
    assert abs(trade.pnl_cents - (100 - 30 - expected_fee)) < 1e-9


def test_sell_yes_loses_when_settles_yes() -> None:
    book = PaperBook()
    book.record_fill(_fill(
        gate_side="sell_yes", kalshi_side="no", entry_price_cents=30,
    ))
    trade = book.settle("KXBTC-26MAY1810-B77150", settled_yes=True)
    assert trade is not None
    assert trade.won is False
    expected_fee = KalshiFeeModel().per_contract_cents(30)
    assert abs(trade.pnl_cents - (0 - 30 - expected_fee)) < 1e-9


def test_settle_multi_contract_scales_pnl() -> None:
    book = PaperBook()
    book.record_fill(_fill(kalshi_side="yes", entry_price_cents=20, count=5))
    trade = book.settle("KXBTC-26MAY1810-B77150", settled_yes=True)
    assert trade is not None
    fee_per = KalshiFeeModel().per_contract_cents(20)
    # 5 contracts: payoff 500, cost 100, fee 5*fee_per.
    assert abs(trade.pnl_cents - (500 - 100 - 5 * fee_per)) < 1e-9
    assert trade.risk_cents == 100


def test_settle_unknown_ticker_returns_none() -> None:
    book = PaperBook()
    assert book.settle("NONEXISTENT", settled_yes=True) is None


def test_settle_removes_from_open() -> None:
    book = PaperBook()
    book.record_fill(_fill())
    assert book.open_count == 1
    book.settle("KXBTC-26MAY1810-B77150", settled_yes=True)
    assert book.open_count == 0
    assert book.settled_count == 1


# -------------------- aggregate stats --------------------


def test_summary_aggregates_wins_and_pnl() -> None:
    book = PaperBook()
    # Win: buy yes @ 20, settles yes.
    book.record_fill(_fill(ticker="W", kalshi_side="yes", entry_price_cents=20))
    book.settle("W", settled_yes=True)
    # Loss: buy yes @ 40, settles no.
    book.record_fill(_fill(ticker="L", kalshi_side="yes", entry_price_cents=40))
    book.settle("L", settled_yes=False)

    assert book.settled_count == 2
    assert book.win_rate == 0.5
    fee20 = KalshiFeeModel().per_contract_cents(20)
    fee40 = KalshiFeeModel().per_contract_cents(40)
    expected_pnl = (100 - 20 - fee20) + (0 - 40 - fee40)
    assert abs(book.total_pnl_cents - expected_pnl) < 1e-9
    assert book.total_risk_cents == 60  # 20 + 40
    summary = book.summary()
    assert summary["settled"] == 2.0
    assert summary["wins"] == 1.0


def test_capital_weighted_return_zero_when_no_trades() -> None:
    book = PaperBook()
    assert book.capital_weighted_return == 0.0
    assert book.win_rate == 0.0


def test_capital_weighted_return_computes_ratio() -> None:
    book = PaperBook()
    book.record_fill(_fill(ticker="W", kalshi_side="yes", entry_price_cents=20))
    book.settle("W", settled_yes=True)
    # PnL / risk.
    assert abs(
        book.capital_weighted_return
        - book.total_pnl_cents / book.total_risk_cents
    ) < 1e-12


# -------------------- _RunnerCounters --------------------


def test_runner_counters_add_skip() -> None:
    c = _RunnerCounters()
    c.add_skip("edge_too_small")
    c.add_skip("edge_too_small")
    c.add_skip("sec_to_close_in_dead_zone")
    assert c.skips_by_reason == {
        "edge_too_small": 2,
        "sec_to_close_in_dead_zone": 1,
    }
