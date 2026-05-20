"""Tests for BPrefixAlphaStrategy — the harness-compatible wrapper.

The pure gate (`b_prefix_alpha.evaluate_gate`) is covered by
`tests/test_strategy_b_prefix_alpha.py`. These tests focus on the
strategy class plumbing: WindowOpen caching, per-tick gate calls,
one-trade-per-window discipline, Fill bookkeeping, WindowClose state
reset.
"""
from __future__ import annotations

import math

import pytest

from phantom.strategy.actions import EnterLimit, NoOp
from phantom.strategy.b_prefix_alpha import GateConfig
from phantom.strategy.b_prefix_alpha_strategy import BPrefixAlphaStrategy
from phantom.strategy.events import Fill, Tick, WindowClose, WindowOpen
from phantom.strategy.view import ExternalSnapshot, MarketView


def _osc_prices(n: int, base: float = 77_150.0, amp: float = 30.0) -> tuple[float, ...]:
    """Oscillating prices for non-zero realized vol in tests.

    With amp=30, 30 prices yield sigma_annualized ≈ 0.57 (matches the
    BTC vol regime the model was tuned on). Tests that need a specific
    sigma can pass amp explicitly.
    """
    return tuple(base + (amp if i % 2 == 0 else -amp) for i in range(n))


def _view(
    *,
    market_ticker: str = "KXBTC-26MAY1810-B77150",
    yes_bid_cents: int | None = 20,
    yes_ask_cents: int | None = 24,
    now: float = 1000.0,
    window_close_at: float = 1500.0,        # 500s to close → short band
    window_open_at: float = 0.0,
    external_price: float = 77_150.0,
    external_recent_prices: tuple[float, ...] = (),
    external_healthy: bool = True,
    strike_usd: float | None = 77_100.0,
    cap_strike_usd: float | None = 77_300.0,
) -> MarketView:
    return MarketView(
        market_ticker=market_ticker,
        yes_bid_cents=yes_bid_cents,
        yes_ask_cents=yes_ask_cents,
        window_open_at=window_open_at,
        window_close_at=window_close_at,
        now=now,
        recent_kalshi_ticks=(),
        external=ExternalSnapshot(
            price=external_price,
            ts=window_open_at,
            recent_prices=external_recent_prices,
            healthy=external_healthy,
        ),
        position=None,
        strike_usd=strike_usd,
        cap_strike_usd=cap_strike_usd,
    )


def _wopen(ticker: str = "KXBTC-26MAY1810-B77150") -> WindowOpen:
    return WindowOpen(
        market_ticker=ticker, window_open_at=0.0, window_close_at=1500.0,
    )


def _tick(ts: float = 1000.0, bid: int | None = 20, ask: int | None = 24) -> Tick:
    return Tick(
        market_ticker="KXBTC-26MAY1810-B77150",
        ts=ts, sequence=1,
        yes_bid_cents=bid, yes_ask_cents=ask,
    )


# -------------------- constructor validation --------------------


def test_constructor_rejects_invalid_size() -> None:
    with pytest.raises(ValueError, match="size_per_entry"):
        BPrefixAlphaStrategy(size_per_entry=0)


def test_constructor_rejects_invalid_vol_samples() -> None:
    with pytest.raises(ValueError, match="min_vol_samples"):
        BPrefixAlphaStrategy(min_vol_samples=1)


def test_constructor_rejects_invalid_interval() -> None:
    with pytest.raises(ValueError, match="interval_seconds"):
        BPrefixAlphaStrategy(interval_seconds=0)


# -------------------- WindowOpen behavior --------------------


def test_window_open_caches_when_inputs_good() -> None:
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        _wopen(),
        _view(external_recent_prices=_osc_prices(30)),
    )
    assert actions == ()  # no skip


def test_window_open_skips_when_strike_missing() -> None:
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        _wopen(),
        _view(strike_usd=None, external_recent_prices=_osc_prices(30)),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "not_a_range_bin" in actions[0].reason


def test_window_open_skips_when_cap_missing() -> None:
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        _wopen(),
        _view(cap_strike_usd=None, external_recent_prices=_osc_prices(30)),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "not_a_range_bin" in actions[0].reason


def test_window_open_skips_when_degenerate_bin() -> None:
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        _wopen(),
        _view(
            strike_usd=77_100.0, cap_strike_usd=77_100.0,
            external_recent_prices=_osc_prices(30),
        ),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "degenerate_bin" in actions[0].reason


def test_window_open_skips_when_external_unhealthy() -> None:
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        _wopen(),
        _view(
            external_healthy=False,
            external_recent_prices=_osc_prices(30),
        ),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "external_unhealthy" in actions[0].reason


def test_window_open_skips_when_too_few_recent_prices() -> None:
    strat = BPrefixAlphaStrategy(min_vol_samples=10)
    actions = strat.on_event(
        _wopen(),
        _view(external_recent_prices=_osc_prices(5)),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "insufficient_vol_samples" in actions[0].reason


def test_window_open_skips_when_sigma_unestimable_constant_prices() -> None:
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        _wopen(),
        _view(external_recent_prices=tuple(77_150.0 for _ in range(30))),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert "sigma_unestimable" in actions[0].reason


# -------------------- per-tick gate dispatch --------------------


def test_tick_before_window_open_is_noop() -> None:
    """Ticks without prior cached state must not crash."""
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(_tick(), _view())
    assert actions == ()


def test_tick_after_skipped_window_is_noop() -> None:
    """If WindowOpen skipped, ticks must short-circuit."""
    strat = BPrefixAlphaStrategy()
    # Skipped at WindowOpen (no recent_prices).
    strat.on_event(_wopen(), _view())
    actions = strat.on_event(_tick(), _view())
    assert actions == ()


def test_tick_with_passing_gate_emits_buy_yes_enter_limit() -> None:
    """Spot $77,150 in bin [77,100, 77,300], sigma derived from osc prices,
    market mid 22c → model says ≈40%, edge ≈+18c → BUY YES."""
    strat = BPrefixAlphaStrategy()
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    actions = strat.on_event(_tick(), _view(external_recent_prices=_osc_prices(30)))
    assert len(actions) == 1
    assert isinstance(actions[0], EnterLimit)
    el = actions[0]
    assert el.side == "yes"
    assert el.price_cents == 24  # ask
    assert el.action == "buy"
    assert el.count == 1
    assert el.market_ticker == "KXBTC-26MAY1810-B77150"


def test_tick_with_sell_gate_emits_buy_no_at_inverted_price() -> None:
    """If gate says SELL YES at bid=70, the strategy converts to BUY NO at 30c."""
    strat = BPrefixAlphaStrategy()
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    # Set bid=70 ask=74 → mid=72 → implied 40% → edge ≈ -32c → SELL YES.
    actions = strat.on_event(
        _tick(bid=70, ask=74),
        _view(yes_bid_cents=70, yes_ask_cents=74,
              external_recent_prices=_osc_prices(30)),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], EnterLimit)
    el = actions[0]
    assert el.side == "no"
    # SELL YES at bid 70 → BUY NO at 100 - 70 = 30.
    assert el.price_cents == 30
    assert el.action == "buy"


def test_tick_with_skipping_gate_emits_noop_with_reason() -> None:
    """When the gate skips (e.g., sec in dead zone), strategy emits NoOp."""
    strat = BPrefixAlphaStrategy()
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    # Force sec_to_close into the 10-30 min dead zone: tick at now=0,
    # window_close=1000 → 1000s to close (16 min, dead zone).
    view_in_deadzone = _view(
        now=0.0, window_close_at=1000.0,
        external_recent_prices=_osc_prices(30),
    )
    actions = strat.on_event(
        Tick(
            market_ticker="KXBTC-26MAY1810-B77150",
            ts=0.0, sequence=1,
            yes_bid_cents=20, yes_ask_cents=24,
        ),
        view_in_deadzone,
    )
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert actions[0].reason == "sec_to_close_in_dead_zone"


def test_one_trade_per_window() -> None:
    """After a Fill records the position, subsequent ticks are no-ops."""
    strat = BPrefixAlphaStrategy()
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    actions1 = strat.on_event(_tick(), _view(external_recent_prices=_osc_prices(30)))
    assert isinstance(actions1[0], EnterLimit)
    # Simulate fill — record position.
    strat.on_event(
        Fill(
            order_id="o1", client_order_id=actions1[0].client_order_id,
            market_ticker="KXBTC-26MAY1810-B77150",
            side="yes", price_cents=24, count=1, ts=1000.5,
            action="buy",
        ),
        _view(external_recent_prices=_osc_prices(30)),
    )
    # Next tick — no further entries.
    actions2 = strat.on_event(_tick(ts=1100.0), _view(external_recent_prices=_osc_prices(30)))
    assert actions2 == ()


def test_sell_fill_is_ignored() -> None:
    """v1 holds to settlement; sell fills (if any) are no-ops."""
    strat = BPrefixAlphaStrategy()
    actions = strat.on_event(
        Fill(
            order_id="o1", client_order_id="c1",
            market_ticker="KXBTC-26MAY1810-B77150",
            side="yes", price_cents=50, count=1, ts=1000.5,
            action="sell",
        ),
        _view(),
    )
    assert actions == ()


# -------------------- WindowClose state reset --------------------


def test_window_close_clears_state() -> None:
    strat = BPrefixAlphaStrategy()
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    # Confirm cached.
    assert strat._cached is not None  # type: ignore[attr-defined]
    strat.on_event(
        WindowClose(
            market_ticker="KXBTC-26MAY1810-B77150",
            closed_at=1500.0, resolution="yes",
        ),
        _view(),
    )
    assert strat._cached is None  # type: ignore[attr-defined]
    assert strat._position is None  # type: ignore[attr-defined]


def test_on_window_close_returns_report() -> None:
    strat = BPrefixAlphaStrategy()
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    strat.on_event(_tick(), _view(external_recent_prices=_osc_prices(30)))
    report = strat.on_window_close(_view())
    assert report.market_ticker == "KXBTC-26MAY1810-B77150"
    assert report.decisions == 1
    # State should be cleared.
    assert strat._cached is None  # type: ignore[attr-defined]


# -------------------- custom config --------------------


def test_custom_min_edge_threshold_propagates() -> None:
    """A stricter min_edge gate rejects what the default would accept."""
    cfg = GateConfig(min_edge_cents=50.0)
    strat = BPrefixAlphaStrategy(config=cfg)
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    actions = strat.on_event(_tick(), _view(external_recent_prices=_osc_prices(30)))
    assert len(actions) == 1
    assert isinstance(actions[0], NoOp)
    assert actions[0].reason == "edge_too_small"


def test_size_per_entry_propagates_to_enter_limit() -> None:
    strat = BPrefixAlphaStrategy(size_per_entry=5)
    strat.on_event(_wopen(), _view(external_recent_prices=_osc_prices(30)))
    actions = strat.on_event(_tick(), _view(external_recent_prices=_osc_prices(30)))
    assert isinstance(actions[0], EnterLimit)
    assert actions[0].count == 5


# -------------------- protocol conformance --------------------


def test_strategy_implements_protocol() -> None:
    """BPrefixAlphaStrategy satisfies the Strategy Protocol (runtime check)."""
    from phantom.strategy.base import Strategy
    strat = BPrefixAlphaStrategy()
    assert isinstance(strat, Strategy)
    assert strat.name == "b_prefix_alpha"


def test_realized_vol_finite_check() -> None:
    """Sanity: realized_volatility on _osc_prices returns a finite positive."""
    from phantom.signals.realized_vol import realized_volatility
    sigma = realized_volatility(
        list(_osc_prices(30)), interval_seconds=60.0, min_samples=10,
    )
    assert sigma is not None
    assert math.isfinite(sigma)
    assert sigma > 0


# -----------------------------------------------------------------------------
# End-to-end integration: strategy through the real harness on loader windows
# -----------------------------------------------------------------------------


def test_e2e_strategy_through_run_backtest_emits_trade() -> None:
    """End-to-end smoke: load a B-prefix window from kalshi_db (with
    recent_prices populated by the loader), run BPrefixAlphaStrategy
    through `run_backtest`, verify it produced exactly one entry that
    held to settlement and the PnL accounts for the outcome.

    This is the most important integration test in the file - it
    confirms the strategy plugs into the existing harness end-to-end.
    """
    import duckdb

    from phantom.backtest.harness import run_backtest
    from phantom.backtest.loaders.binance_historical import (
        KlineRecord,
        insert_klines,
        open_binance_db,
    )
    from phantom.backtest.loaders.kalshi_db import (
        RealKalshiConfig,
        generate_real_kalshi_windows,
    )

    # Build an in-memory Kalshi DB with one B-prefix bin.
    kalshi = duckdb.connect(":memory:")
    kalshi.execute("""
        CREATE TABLE trades (
            ticker TEXT, ts_ms BIGINT, price_cents INTEGER,
            count INTEGER, taker_side TEXT,
            PRIMARY KEY (ticker, ts_ms, price_cents, taker_side, count)
        );
        CREATE TABLE markets (
            ticker TEXT PRIMARY KEY,
            series TEXT NOT NULL, strike_usd DOUBLE NOT NULL,
            close_time_ms BIGINT NOT NULL, cap_strike_usd DOUBLE
        );
    """)
    from datetime import UTC, datetime
    close_ms = int(datetime(2026, 5, 14, 17, tzinfo=UTC).timestamp() * 1000)
    open_ms = close_ms - 3_600_000

    ticker = "KXBTC-26MAY1417-B77150"
    kalshi.execute(
        "INSERT INTO markets VALUES (?, ?, ?, ?, ?)",
        [ticker, "KXBTC", 77_100.0, close_ms, 77_300.0],
    )
    # 5 trades around open+30min (sec_to_close=1800s = inside long band).
    # Price 5c → mid=5; the model says implied ≈ 24% so edge ≈ +19c
    # which crosses the 5c minimum gate.
    for i in range(5):
        kalshi.execute(
            "INSERT INTO trades VALUES (?, ?, ?, ?, ?)",
            [ticker, open_ms + (i + 30) * 60_000, 5, 1, "yes"],
        )

    # Binance: oscillating prices around 77,150 for vol estimation,
    # spanning [open - 60min, close + 10min] so all lookups + lookback
    # are satisfied. amp=30 gives sigma ≈ 0.57 (model-friendly).
    binance = open_binance_db(":memory:")
    bars = []
    for i in range(130):
        # First 60 bars are pre-open; last 70 cover window + buffer.
        p = 77_150.0 + (30.0 if i % 2 == 0 else -30.0)
        bars.append(KlineRecord(
            symbol="BTCUSDT", interval="1m",
            open_ms=open_ms - 60 * 60_000 + i * 60_000,
            open_price=p, high_price=p, low_price=p, close_price=p,
            volume=1.0,
        ))
    insert_klines(binance, bars)

    # Load the window. recent_prices_lookback_minutes default = 30.
    ds = generate_real_kalshi_windows(
        kalshi, binance, open_ms - 3_600_000, close_ms + 3_600_000,
        config=RealKalshiConfig(min_trades_per_window=3),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert w.cap_strike_usd == 77_300.0
    assert w.strike_usd == 77_100.0
    assert len(w.external_at_open.recent_prices) >= 30
    # Final spot ≈ 77150 (oscillating), so resolution = YES.
    assert w.resolution == "yes"

    # Run BPrefixAlphaStrategy through run_backtest.
    result = run_backtest(
        ds.windows,
        strategy_factory=lambda: BPrefixAlphaStrategy(),
    )

    # The strategy should have emitted exactly one BUY YES decision
    # (mid = 5, model implied ≈ 0.24, edge ≈ +19c, sec=1800s).
    assert result.decisions == 1
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.market_ticker == ticker
    assert trade.side == "yes"
    # Held to settlement; resolution = YES → win at 100c.
    assert trade.outcome == "win_at_close"
    assert trade.entry_price_cents == 5 + 1  # ask = mid + 1 with default spread
    assert trade.exit_price_cents == 100
    # PnL positive (paid ~6c, redeemed at 100c, minus fees ~0.4c).
    assert trade.pnl_cents > 80


def test_e2e_strategy_skips_window_without_recent_prices() -> None:
    """If the loader returns recent_prices=() (disabled via lookback=0),
    BPrefixAlphaStrategy correctly skips the window."""
    import duckdb

    from phantom.backtest.harness import run_backtest
    from phantom.backtest.loaders.binance_historical import (
        KlineRecord,
        insert_klines,
        open_binance_db,
    )
    from phantom.backtest.loaders.kalshi_db import (
        RealKalshiConfig,
        generate_real_kalshi_windows,
    )

    kalshi = duckdb.connect(":memory:")
    kalshi.execute("""
        CREATE TABLE trades (
            ticker TEXT, ts_ms BIGINT, price_cents INTEGER,
            count INTEGER, taker_side TEXT,
            PRIMARY KEY (ticker, ts_ms, price_cents, taker_side, count)
        );
        CREATE TABLE markets (
            ticker TEXT PRIMARY KEY,
            series TEXT NOT NULL, strike_usd DOUBLE NOT NULL,
            close_time_ms BIGINT NOT NULL, cap_strike_usd DOUBLE
        );
    """)
    from datetime import UTC, datetime
    close_ms = int(datetime(2026, 5, 14, 17, tzinfo=UTC).timestamp() * 1000)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    kalshi.execute(
        "INSERT INTO markets VALUES (?, ?, ?, ?, ?)",
        [ticker, "KXBTC", 77_100.0, close_ms, 77_300.0],
    )
    for i in range(5):
        kalshi.execute(
            "INSERT INTO trades VALUES (?, ?, ?, ?, ?)",
            [ticker, open_ms + (i + 30) * 60_000, 22, 1, "yes"],
        )
    binance = open_binance_db(":memory:")
    bars = [
        KlineRecord(
            symbol="BTCUSDT", interval="1m",
            open_ms=open_ms - 60 * 60_000 + i * 60_000,
            open_price=77_150.0, high_price=77_150.0,
            low_price=77_150.0, close_price=77_150.0, volume=1.0,
        )
        for i in range(130)
    ]
    insert_klines(binance, bars)

    # Disable recent_prices.
    ds = generate_real_kalshi_windows(
        kalshi, binance, open_ms - 3_600_000, close_ms + 3_600_000,
        config=RealKalshiConfig(recent_prices_lookback_minutes=0),
    )
    assert len(ds.windows) == 1
    assert ds.windows[0].external_at_open.recent_prices == ()

    result = run_backtest(
        ds.windows,
        strategy_factory=lambda: BPrefixAlphaStrategy(),
    )
    # No decisions (window skipped at WindowOpen due to no recent_prices);
    # the open-skip counts as 1 skip.
    assert result.decisions == 0
    assert result.skips >= 1
    assert result.trades == ()
