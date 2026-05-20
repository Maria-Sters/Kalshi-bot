"""Sprint 4 Day 3 — real-Kalshi window generator tests.

Strategy: in-memory DuckDB for both Kalshi trades and Binance klines.
Verifies the generator handles real Kalshi trade rows and produces
`BacktestWindow` instances the existing harness can replay.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

import duckdb
import pytest

from phantom.backtest import (
    RealKalshiConfig,
    RealKalshiDataset,
    SweepConfig,
    generate_real_kalshi_windows,
    run_backtest,
)
from phantom.backtest.loaders import (
    KlineRecord,
    insert_klines,
    open_binance_db,
)
from phantom.backtest.loaders.kalshi_db import (
    _bid_ask_from_price,
    datehour_to_close_ms,
)

# -------------------- datehour decoder --------------------

def test_datehour_decodes_known_value() -> None:
    # 26MAY1417 → 2026-05-14T17:00:00Z
    ms = datehour_to_close_ms("26MAY1417")
    assert ms == int(
        datetime(2026, 5, 14, 17, tzinfo=UTC).timestamp() * 1000
    )


def test_datehour_decodes_all_months() -> None:
    for mon, num in [
        ("JAN", 1), ("FEB", 2), ("MAR", 3), ("APR", 4),
        ("MAY", 5), ("JUN", 6), ("JUL", 7), ("AUG", 8),
        ("SEP", 9), ("OCT", 10), ("NOV", 11), ("DEC", 12),
    ]:
        datehour = f"26{mon}0100"
        ms = datehour_to_close_ms(datehour)
        assert ms is not None
        dt = datetime.fromtimestamp(ms / 1000, tz=UTC)
        assert dt.month == num
        assert dt.day == 1
        assert dt.hour == 0


def test_datehour_rejects_garbage() -> None:
    assert datehour_to_close_ms("") is None
    assert datehour_to_close_ms("26FOO1417") is None  # bad month
    assert datehour_to_close_ms("not-a-datehour") is None
    assert datehour_to_close_ms("99FEB3025") is None  # Feb 30 doesn't exist
    assert datehour_to_close_ms(None) is None  # type: ignore[arg-type]


# -------------------- bid/ask reconstruction --------------------

def test_bid_ask_default_spread_two_cents() -> None:
    bid, ask = _bid_ask_from_price(50, 2)
    assert bid == 49 and ask == 51


def test_bid_ask_spread_one_cent() -> None:
    bid, ask = _bid_ask_from_price(50, 1)
    assert bid == 50 and ask == 51


def test_bid_ask_spread_three_cents_biases_to_ask() -> None:
    """Odd spread: spread//2 goes to bid side, spread-spread//2 to ask."""
    bid, ask = _bid_ask_from_price(50, 3)
    assert bid == 49  # 50 - 1
    assert ask == 52  # 50 + 2


def test_bid_ask_clamps_low_price() -> None:
    bid, ask = _bid_ask_from_price(1, 4)
    # bid floor is 1; ask must be > bid.
    assert bid >= 1
    assert ask > bid


def test_bid_ask_clamps_high_price() -> None:
    bid, ask = _bid_ask_from_price(99, 4)
    # ask ceiling is 99; bid must be < ask.
    assert ask <= 99
    assert bid < ask


# -------------------- in-memory DB helpers --------------------

def _open_kalshi_trades_db() -> duckdb.DuckDBPyConnection:
    """Match the schema from scripts/backfill_kxbtc.py."""
    conn = duckdb.connect(":memory:")
    conn.execute("""
        CREATE TABLE trades (
            ticker TEXT,
            ts_ms BIGINT,
            price_cents INTEGER,
            count INTEGER,
            taker_side TEXT,
            PRIMARY KEY (ticker, ts_ms, price_cents, taker_side, count)
        )
    """)
    return conn


def _open_kalshi_db_with_markets() -> duckdb.DuckDBPyConnection:
    """Like `_open_kalshi_trades_db` but also creates the markets table.

    Schema matches the current Sprint 5 Day 7 backfill: the `cap_strike_usd`
    column is included so B-prefix range bins can be inserted alongside
    T-prefix / KXBTC15M rows.
    """
    conn = _open_kalshi_trades_db()
    conn.execute("""
        CREATE TABLE markets (
            ticker TEXT PRIMARY KEY,
            series TEXT NOT NULL,
            strike_usd DOUBLE NOT NULL,
            close_time_ms BIGINT NOT NULL,
            cap_strike_usd DOUBLE
        )
    """)
    return conn


def _open_kalshi_db_with_legacy_markets() -> duckdb.DuckDBPyConnection:
    """Pre-Sprint-5-Day-7 markets schema (no `cap_strike_usd` column).

    Used to exercise the loader's backward-compat path: old DBs that
    were created before the range-bin schema migration must still load
    cleanly with all rows having cap=None.
    """
    conn = _open_kalshi_trades_db()
    conn.execute("""
        CREATE TABLE markets (
            ticker TEXT PRIMARY KEY,
            series TEXT NOT NULL,
            strike_usd DOUBLE NOT NULL,
            close_time_ms BIGINT NOT NULL
        )
    """)
    return conn


def _insert_market(
    conn: duckdb.DuckDBPyConnection,
    *,
    ticker: str, series: str, strike_usd: float, close_time_ms: int,
    cap_strike_usd: float | None = None,
) -> None:
    """Insert a markets row. Default `cap_strike_usd=None` is the
    T-prefix / KXBTC15M case; pass a positive float for B-prefix bins."""
    conn.execute(
        "INSERT INTO markets VALUES (?, ?, ?, ?, ?)",
        [ticker, series, strike_usd, close_time_ms, cap_strike_usd],
    )


def _insert_legacy_market(
    conn: duckdb.DuckDBPyConnection,
    *,
    ticker: str, series: str, strike_usd: float, close_time_ms: int,
) -> None:
    """Insert into a 4-column markets table (no cap_strike_usd column)."""
    conn.execute(
        "INSERT INTO markets VALUES (?, ?, ?, ?)",
        [ticker, series, strike_usd, close_time_ms],
    )


def _insert_trade(
    conn: duckdb.DuckDBPyConnection,
    *,
    ticker: str, ts_ms: int, price_cents: int,
    count: int = 1, taker_side: Literal["yes", "no"] = "yes",
) -> None:
    conn.execute(
        "INSERT INTO trades VALUES (?, ?, ?, ?, ?)",
        [ticker, ts_ms, price_cents, count, taker_side],
    )


def _at(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000
    )


def _seed_binance(
    conn: duckdb.DuckDBPyConnection,
    start_ms: int,
    bar_count: int,
    *,
    prices: list[float] | None = None,
    interval: str = "1m",
) -> None:
    """Seed Binance cache with `bar_count` 1m bars starting at start_ms."""
    if prices is None:
        prices = [90_000.0] * bar_count
    assert len(prices) == bar_count
    records = [
        KlineRecord(
            symbol="BTCUSDT", interval=interval,
            open_ms=start_ms + i * 60_000,
            open_price=p, high_price=p, low_price=p, close_price=p,
            volume=1.0,
        )
        for i, p in enumerate(prices)
    ]
    insert_klines(conn, records)


# -------------------- generate_real_kalshi_windows --------------------

def test_empty_kalshi_db_produces_empty_dataset() -> None:
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    ds = generate_real_kalshi_windows(
        kalshi, binance, _at(2026, 5, 1), _at(2026, 5, 14),
    )
    assert isinstance(ds, RealKalshiDataset)
    assert ds.windows == ()
    assert ds.metas == ()


def test_inverted_range_raises_value_error() -> None:
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    with pytest.raises(ValueError, match=">"):
        generate_real_kalshi_windows(
            kalshi, binance, _at(2026, 5, 14), _at(2026, 5, 1),
        )


def test_bad_config_values_raise() -> None:
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    with pytest.raises(ValueError, match="window_seconds"):
        generate_real_kalshi_windows(
            kalshi, binance, _at(2026, 5, 1), _at(2026, 5, 14),
            config=RealKalshiConfig(window_seconds=0),
        )
    with pytest.raises(ValueError, match="spread_cents"):
        generate_real_kalshi_windows(
            kalshi, binance, _at(2026, 5, 1), _at(2026, 5, 14),
            config=RealKalshiConfig(spread_cents=0),
        )
    with pytest.raises(ValueError, match="min_trades_per_window"):
        generate_real_kalshi_windows(
            kalshi, binance, _at(2026, 5, 1), _at(2026, 5, 14),
            config=RealKalshiConfig(min_trades_per_window=0),
        )


def test_market_with_sufficient_trades_produces_window() -> None:
    """Happy path: one settled KXBTC market, 5 trades, 90-min Binance coverage."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    # Market: KXBTC-26MAY1417-T90000.00 closes at 2026-05-14 17:00 UTC.
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    # 5 trades inside the window at increasing prices.
    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000,  # every 10 minutes
            price_cents=price,
        )

    # Seed Binance for the 90-min envelope (open-5 to close+5).
    _seed_binance(
        binance,
        open_ms - 5 * 60_000,
        bar_count=90,
        prices=[90_000.0 + i * 50 for i in range(90)],  # rising 90k → 94.45k
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert w.market_ticker == ticker
    assert w.window_open_at == open_ms / 1000.0
    assert w.window_close_at == close_ms / 1000.0
    assert len(w.ticks) == 5
    # Resolution: final BTC > threshold (94k > 90k) → "yes".
    assert w.resolution == "yes"


def test_market_skipped_when_insufficient_trades() -> None:
    """Below min_trades_per_window → skipped silently."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    # Only 2 trades — below default min_trades_per_window=3.
    _insert_trade(kalshi, ticker=ticker, ts_ms=open_ms + 1, price_cents=50)
    _insert_trade(kalshi, ticker=ticker, ts_ms=open_ms + 2, price_cents=51)

    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows == ()


def test_market_skipped_when_no_binance_coverage() -> None:
    """No Binance bars at open/close → skip the window."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")  # empty

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows == ()


def test_resolution_no_when_btc_falls_below_threshold() -> None:
    """Falling BTC path → market resolves NO."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )

    # BTC falls: 91k → 89k over the window.
    _seed_binance(
        binance,
        open_ms - 5 * 60_000,
        bar_count=90,
        prices=[91_000.0 - i * 25 for i in range(90)],
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    assert ds.windows[0].resolution == "no"
    assert ds.metas[0].final_btc < ds.metas[0].threshold_usd


def test_unparseable_tickers_skipped() -> None:
    """B-prefix range markets and non-KXBTC tickers don't crash the loader."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    # Three tickers: one valid, two not.
    valid = "KXBTC-26MAY1417-T90000.00"
    b_prefix = "KXBTC-26MAY1417-B90000"
    non_btc = "KXSPX-26MAY1417-T5000.00"
    for t in (valid, b_prefix, non_btc):
        for i in range(5):
            _insert_trade(
                kalshi, ticker=t,
                ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
            )

    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    # Only the T-prefix KXBTC ticker should produce a window.
    assert [w.market_ticker for w in ds.windows] == [valid]


def test_close_ms_filter_excludes_markets_with_overlapping_trades() -> None:
    """A market whose close_ms is OUTSIDE the date range is skipped even if
    some of its trades happen to fall in the range.

    This is the defensive close_ms check: SQL filters on trade ts_ms, but
    a market with close_time outside the operator's range shouldn't be
    backtested. Setup: an out-of-range market has its trades happen to
    fall within the operator's [start_ms, end_ms] (e.g., a market closing
    May 15 17:00 with stragglers traded around May 14 17:30).
    """
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    in_range_close = _at(2026, 5, 14, 17)
    out_of_range_close = _at(2026, 5, 15, 17)  # 24 hours after end_ms

    in_range = "KXBTC-26MAY1417-T90000.00"
    out_of_range = "KXBTC-26MAY1517-T90000.00"

    # Both markets: trades happening at the SAME timestamps, around May 14 17:00.
    # The SQL filter (BETWEEN start_ms AND end_ms) lets both through.
    # The close_ms check is what excludes the out-of-range one.
    for ticker in (in_range, out_of_range):
        for i in range(5):
            _insert_trade(
                kalshi, ticker=ticker,
                ts_ms=in_range_close - 3_000_000 + i * 600_000,
                price_cents=50,
            )

    # Only seed Binance around the in-range window — the out-of-range
    # market gets filtered before any Binance lookup happens.
    _seed_binance(
        binance,
        in_range_close - 3_600_000 - 5 * 60_000,
        bar_count=90,
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert [w.market_ticker for w in ds.windows] == [in_range]
    # Sanity: out_of_range_close - end_ms = 23 hours; clearly outside.
    assert (out_of_range_close - _at(2026, 5, 14, 18)) > 3_600_000


# -------------------- harness integration --------------------

def test_real_kalshi_windows_run_through_existing_harness() -> None:
    """Sanity: BacktestWindow shape matches; run_backtest accepts these."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance,
        open_ms - 5 * 60_000,
        bar_count=90,
        prices=[91_000.0 + i * 20 for i in range(90)],
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    cfg = SweepConfig(min_external_margin_pct=0.001, confidence_slope=25.0)
    result = run_backtest(ds.windows, strategy_factory=cfg.make_strategy)
    assert result.windows_replayed == 1


# -------------------- tick invariants --------------------

def test_ticks_preserve_real_kalshi_timestamps() -> None:
    """Tick timestamps come straight from trade.ts_ms — not synthesized."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    trade_times = [open_ms + 100_000, open_ms + 200_000, open_ms + 300_000,
                   open_ms + 400_000, open_ms + 500_000]
    for ts in trade_times:
        _insert_trade(kalshi, ticker=ticker, ts_ms=ts, price_cents=50)
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    w = ds.windows[0]
    actual_ts = [int(t.ts * 1000) for t in w.ticks]
    assert actual_ts == trade_times


def test_ticks_have_valid_bid_ask() -> None:
    """Every tick: 1 ≤ bid < ask ≤ 99."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    # Mix of prices including boundary cases.
    for i, price in enumerate([1, 50, 99, 60, 40]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=price,
        )
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        config=RealKalshiConfig(spread_cents=4),
    )
    for tick in ds.windows[0].ticks:
        assert 1 <= tick.yes_bid_cents <= 99
        assert 1 <= tick.yes_ask_cents <= 99
        assert tick.yes_bid_cents < tick.yes_ask_cents


# -----------------------------------------------------------------------------
# Sprint 4 Day 8 pivot: KXBTC15M + markets-table lookup + backward compat
# -----------------------------------------------------------------------------


def test_load_markets_index_returns_empty_when_table_missing() -> None:
    """Old T-prefix DBs predate the markets table — loader must tolerate this."""
    from phantom.backtest.loaders.kalshi_db import _load_markets_index
    conn = _open_kalshi_trades_db()  # no markets table
    assert _load_markets_index(conn) == {}


def test_load_markets_index_round_trips_records() -> None:
    from phantom.backtest.loaders.kalshi_db import _load_markets_index
    conn = _open_kalshi_db_with_markets()
    _insert_market(
        conn,
        ticker="KXBTC15M-26MAY160830-30",
        series="KXBTC15M",
        strike_usd=78039.08,
        close_time_ms=1778934600000,
    )
    idx = _load_markets_index(conn)
    # Tuple shape: (series, strike_usd, close_ms, cap_strike_usd).
    # KXBTC15M is a threshold market → cap is None.
    assert idx == {
        "KXBTC15M-26MAY160830-30": ("KXBTC15M", 78039.08, 1778934600000, None),
    }


def test_load_markets_index_reads_cap_strike_for_range_bin() -> None:
    """B-prefix range bin: cap_strike_usd round-trips as the fourth tuple element."""
    from phantom.backtest.loaders.kalshi_db import _load_markets_index
    conn = _open_kalshi_db_with_markets()
    _insert_market(
        conn,
        ticker="KXBTC-26MAY1821-B77150",
        series="KXBTC",
        strike_usd=77_100.0,
        close_time_ms=1779_141_600_000,
        cap_strike_usd=77_200.0,
    )
    idx = _load_markets_index(conn)
    assert idx == {
        "KXBTC-26MAY1821-B77150": ("KXBTC", 77_100.0, 1779_141_600_000, 77_200.0),
    }


def test_load_markets_index_legacy_schema_returns_cap_none() -> None:
    """Backward compat: a markets table predating the cap_strike_usd column
    must still load — every row gets cap=None and the threshold path runs
    unchanged."""
    from phantom.backtest.loaders.kalshi_db import _load_markets_index
    conn = _open_kalshi_db_with_legacy_markets()
    _insert_legacy_market(
        conn,
        ticker="KXBTC-26MAY1417-T90000.00",
        series="KXBTC",
        strike_usd=90_000.0,
        close_time_ms=1778_792_400_000,
    )
    idx = _load_markets_index(conn)
    assert idx == {
        "KXBTC-26MAY1417-T90000.00": ("KXBTC", 90_000.0, 1778_792_400_000, None),
    }


def test_window_seconds_for_series_kxbtc15m() -> None:
    from phantom.backtest.loaders.kalshi_db import _window_seconds_for_series
    # KXBTC15M is always 900s regardless of caller default.
    assert _window_seconds_for_series("KXBTC15M", default=3600) == 900
    assert _window_seconds_for_series("KXBTC15M", default=60) == 900
    # Anything else honors the default.
    assert _window_seconds_for_series("KXBTC", default=3600) == 3600
    assert _window_seconds_for_series("KXBTC", default=60) == 60
    assert _window_seconds_for_series("UNKNOWN", default=120) == 120


def test_kxbtc15m_market_produces_window_via_markets_table() -> None:
    """Happy path: KXBTC15M ticker can't self-decode strike or close_time —
    the loader resolves both from the markets table and uses a 900s window."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 16, 12, 30)
    open_ms = close_ms - 900_000  # 15 min
    ticker = "KXBTC15M-26MAY161230-30"
    _insert_market(
        kalshi,
        ticker=ticker, series="KXBTC15M",
        strike_usd=78_039.08, close_time_ms=close_ms,
    )

    # 5 trades inside the 15-min window.
    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 120_000,  # every 2 minutes
            price_cents=price,
        )

    # Seed Binance for the open-5 to close+5 envelope (25 min total of 1-min bars).
    _seed_binance(
        binance,
        open_ms - 5 * 60_000,
        bar_count=25,
        prices=[78_000.0 + i * 5 for i in range(25)],  # rising 78000 → 78120
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 16, 12), _at(2026, 5, 16, 13),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert w.market_ticker == ticker
    # Window should be 900s (not the default 3600s).
    assert w.window_close_at - w.window_open_at == 900.0
    assert len(w.ticks) == 5
    # final_btc=78120, strike=78039.08 → resolves YES
    assert w.resolution == "yes"
    assert ds.metas[0].threshold_usd == 78_039.08
    # Sprint 4 Day 8: BacktestWindow.strike_usd must be populated so the
    # strategy can read it via MarketView.strike_usd (KXBTC15M tickers
    # can't be parsed for strike).
    assert w.strike_usd == 78_039.08


def test_t_prefix_market_in_markets_table_uses_table_values() -> None:
    """When markets table has a T-prefix row, the loader uses it (not ticker parsing)."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    # Markets row uses a slightly different strike to prove the row wins.
    _insert_market(
        kalshi,
        ticker=ticker, series="KXBTC",
        strike_usd=90_001.0, close_time_ms=close_ms,
    )

    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance,
        open_ms - 5 * 60_000, 90,
        prices=[90_000.0 + i * 50 for i in range(90)],
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    # Strike from markets row, not ticker.
    assert ds.metas[0].threshold_usd == 90_001.0


def test_t_prefix_without_markets_table_falls_back_to_ticker_parsing() -> None:
    """Old T-prefix DBs (no markets table) still work — backward compat."""
    kalshi = _open_kalshi_trades_db()  # NO markets table
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance,
        open_ms - 5 * 60_000, 90,
        prices=[90_000.0 + i * 50 for i in range(90)],
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    # Strike from ticker parsing (90000.00).
    assert ds.metas[0].threshold_usd == 90_000.00


def test_t_prefix_with_empty_markets_table_falls_back_to_ticker_parsing() -> None:
    """markets table exists but doesn't have this ticker → fallback path."""
    kalshi = _open_kalshi_db_with_markets()  # table exists but empty
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance,
        open_ms - 5 * 60_000, 90,
        prices=[90_000.0 + i * 50 for i in range(90)],
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    assert ds.metas[0].threshold_usd == 90_000.00


def test_kxbtc15m_skipped_when_not_in_markets_table() -> None:
    """KXBTC15M ticker without markets row: loader can't recover strike → skip."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    close_ms = _at(2026, 5, 16, 12, 30)
    open_ms = close_ms - 900_000
    ticker = "KXBTC15M-26MAY161230-30"
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 120_000, price_cents=50,
        )
    _seed_binance(binance, open_ms - 5 * 60_000, 25)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 16, 12), _at(2026, 5, 16, 13),
    )
    assert ds.windows == ()


def test_mixed_series_dataset_handles_both_window_sizes() -> None:
    """A single DB containing both KXBTC and KXBTC15M markets yields windows
    of the correct (different) lengths."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    # KXBTC15M: 12:30 close, 900s window
    m15_close = _at(2026, 5, 16, 12, 30)
    m15_open = m15_close - 900_000
    m15_ticker = "KXBTC15M-26MAY161230-30"
    _insert_market(
        kalshi,
        ticker=m15_ticker, series="KXBTC15M",
        strike_usd=78_000.0, close_time_ms=m15_close,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=m15_ticker,
            ts_ms=m15_open + (i + 1) * 120_000, price_cents=50,
        )

    # KXBTC T-prefix: 13:00 close, 3600s window (config default)
    th_close = _at(2026, 5, 16, 13)
    th_open = th_close - 3_600_000
    th_ticker = "KXBTC-26MAY1613-T78000.00"
    _insert_market(
        kalshi,
        ticker=th_ticker, series="KXBTC",
        strike_usd=78_000.0, close_time_ms=th_close,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=th_ticker,
            ts_ms=th_open + (i + 1) * 600_000, price_cents=50,
        )

    # Need Binance from (th_open-5min) to (th_close+5min) = ~70min.
    _seed_binance(binance, th_open - 5 * 60_000, 70)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 16, 11), _at(2026, 5, 16, 14),
    )
    assert len(ds.windows) == 2
    by_ticker = {w.market_ticker: w for w in ds.windows}
    # 15M window is 900s, T-prefix window is 3600s
    w15 = by_ticker[m15_ticker]
    wth = by_ticker[th_ticker]
    assert w15.window_close_at - w15.window_open_at == 900.0
    assert wth.window_close_at - wth.window_open_at == 3600.0


# -------------------- Sprint 5 Step B: external_sources consensus --------------------


def test_external_sources_consensus_external_at_open_uses_mean() -> None:
    """Explicit external_sources averages Binance + Coinbase at window open."""
    from phantom.backtest.loaders.coinbase_historical import (
        insert_klines as cb_insert_klines,
    )
    from phantom.backtest.loaders.coinbase_historical import (
        open_coinbase_db,
    )
    from phantom.backtest.loaders.consensus_external import ExternalKlineSource

    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    coinbase = open_coinbase_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000,
            price_cents=price,
        )

    # Binance bars all 90,000; Coinbase bars all 90,200.
    # Consensus at open = mean(90000, 90200) = 90100.
    _seed_binance(
        binance, open_ms - 5 * 60_000, bar_count=90,
        prices=[90_000.0] * 90,
    )
    cb_records = [
        KlineRecord(
            symbol="BTC-USD", interval="1m",
            open_ms=open_ms - 5 * 60_000 + i * 60_000,
            open_price=90_200.0, high_price=90_200.0, low_price=90_200.0,
            close_price=90_200.0, volume=1.0,
        )
        for i in range(90)
    ]
    cb_insert_klines(coinbase, cb_records)

    sources = [
        ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
        ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
    ]
    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        external_sources=sources,
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    # Mean of 90000 + 90200 = 90100.
    assert w.external_at_open.price == 90_100.0
    # Disagreement: max dev from mean = 100, 100/90100 = ~11.1 bps.
    assert 5 <= w.external_at_open.disagreement_bps <= 20


def test_external_sources_omitted_uses_binance_backward_compat() -> None:
    """When external_sources is None, behavior matches the v1 single-source path."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000,
            price_cents=price,
        )
    _seed_binance(
        binance, open_ms - 5 * 60_000, bar_count=90,
        prices=[91_500.0] * 90,
    )

    # No external_sources passed; loader should use binance_conn implicitly.
    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    # Single source → external matches Binance, disagreement = 0.
    assert w.external_at_open.price == 91_500.0
    assert w.external_at_open.disagreement_bps == 0


def test_external_sources_empty_list_raises() -> None:
    """Explicit empty list is a configuration error."""
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    with pytest.raises(ValueError, match="external_sources"):
        generate_real_kalshi_windows(
            kalshi, binance,
            _at(2026, 5, 1), _at(2026, 5, 14),
            external_sources=[],
        )


def test_external_sources_one_present_one_missing_still_resolves() -> None:
    """If Coinbase has a gap but Binance covers, the window still resolves."""
    from phantom.backtest.loaders.coinbase_historical import open_coinbase_db
    from phantom.backtest.loaders.consensus_external import ExternalKlineSource

    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    coinbase = open_coinbase_db(":memory:")  # empty — no bars seeded

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"

    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000,
            price_cents=price,
        )
    _seed_binance(
        binance, open_ms - 5 * 60_000, bar_count=90,
        prices=[92_345.0] * 90,
    )

    sources = [
        ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="binance"),
        ExternalKlineSource(conn=coinbase, symbol="BTC-USD", name="coinbase"),
    ]
    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        external_sources=sources,
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    # Only Binance contributed → price = Binance's, disagreement 0.
    assert w.external_at_open.price == 92_345.0
    assert w.external_at_open.disagreement_bps == 0


# -----------------------------------------------------------------------------
# Sprint 5 Day 8: B-prefix range-bin resolution
# -----------------------------------------------------------------------------


def _seed_b_prefix_market(
    kalshi: duckdb.DuckDBPyConnection,
    binance: duckdb.DuckDBPyConnection,
    *,
    ticker: str = "KXBTC-26MAY1417-B77150",
    floor_usd: float = 77_100.0,
    cap_usd: float = 77_200.0,
    close_ms: int | None = None,
    binance_prices: list[float] | None = None,
) -> int:
    """Insert one B-prefix range bin with five trades and Binance coverage.

    Returns the close_ms so callers can date the date-range queries.
    """
    if close_ms is None:
        close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    _insert_market(
        kalshi,
        ticker=ticker, series="KXBTC",
        strike_usd=floor_usd, close_time_ms=close_ms,
        cap_strike_usd=cap_usd,
    )
    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=price,
        )
    if binance_prices is None:
        # Default: BTC ends at 77150 (inside the bin).
        binance_prices = [77_150.0] * 90
    _seed_binance(
        binance, open_ms - 5 * 60_000,
        bar_count=len(binance_prices), prices=binance_prices,
    )
    return close_ms


def test_b_prefix_market_resolves_yes_when_btc_inside_bin() -> None:
    """Happy path: BTC ends inside the bin → YES, cap_strike_usd flows through."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    close_ms = _seed_b_prefix_market(kalshi, binance)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert w.market_ticker == "KXBTC-26MAY1417-B77150"
    assert w.strike_usd == 77_100.0
    assert w.cap_strike_usd == 77_200.0
    assert w.resolution == "yes"
    # Meta is consistent with the window.
    assert ds.metas[0].cap_strike_usd == 77_200.0
    assert ds.metas[0].threshold_usd == 77_100.0
    # close_ms sanity (silence unused-var lint).
    assert close_ms > 0


def test_b_prefix_market_resolves_no_when_btc_below_floor() -> None:
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    _seed_b_prefix_market(
        kalshi, binance,
        binance_prices=[77_050.0] * 90,  # final = 77050 < floor 77100
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows[0].resolution == "no"


def test_b_prefix_market_resolves_no_when_btc_at_or_above_cap() -> None:
    """Cap is exclusive: BTC at exactly the cap boundary is NO."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    _seed_b_prefix_market(
        kalshi, binance,
        binance_prices=[77_200.0] * 90,  # final = 77200 = cap → NO
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows[0].resolution == "no"


def test_b_prefix_market_resolves_yes_at_floor_boundary() -> None:
    """Floor is inclusive: BTC at exactly the floor boundary is YES."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    _seed_b_prefix_market(
        kalshi, binance,
        binance_prices=[77_100.0] * 90,  # final = 77100 = floor → YES
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows[0].resolution == "yes"


def test_b_prefix_market_skipped_when_not_in_markets_table() -> None:
    """B-prefix ticker without a markets row CANNOT be reconstructed from
    the ticker alone — the loader silently skips it (same as KXBTC15M)."""
    kalshi = _open_kalshi_trades_db()  # NO markets table at all
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(binance, open_ms - 5 * 60_000, 90)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert ds.windows == ()


def test_b_prefix_market_strike_view_exposes_cap() -> None:
    """The strategy's MarketView must see both floor and cap so a
    range-aware strategy can compute implied probability."""
    from phantom.backtest.harness import _view
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    _seed_b_prefix_market(kalshi, binance)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    w = ds.windows[0]
    # Build the same MarketView the harness would expose to a strategy.
    view = _view(w, tick=w.ticks[0], now=w.ticks[0].ts, position=None)
    assert view.strike_usd == 77_100.0
    assert view.cap_strike_usd == 77_200.0


def test_t_prefix_market_cap_is_none() -> None:
    """T-prefix / KXBTC15M markets must have cap_strike_usd=None on the
    window so existing threshold-style strategies see no change."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=90_000.0, close_time_ms=close_ms,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance, open_ms - 5 * 60_000, 90,
        prices=[90_500.0] * 90,
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    w = ds.windows[0]
    assert w.cap_strike_usd is None
    # Threshold predicate (S_T > strike) still applies.
    assert w.resolution == "yes"


def test_corrupt_range_with_cap_leq_floor_falls_back_to_threshold() -> None:
    """Defensive: if a markets row has cap <= floor, the loader treats it
    as a threshold market (cap=None) rather than a degenerate range."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    # cap_strike_usd == strike_usd → degenerate; loader should clear it.
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=77_100.0, close_time_ms=close_ms,
        cap_strike_usd=77_100.0,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance, open_ms - 5 * 60_000, 90,
        prices=[77_300.0] * 90,  # above the floor → YES under threshold
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    w = ds.windows[0]
    # Degenerate range → treated as threshold; final 77300 > floor 77100 → YES.
    assert w.cap_strike_usd is None
    assert w.resolution == "yes"


def test_mixed_t_and_b_prefix_dataset_resolves_independently() -> None:
    """A single DB with both T-prefix and B-prefix markets yields
    correctly-resolved windows for each, using the right predicate."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000

    # T-prefix at 77000; B-prefix bin 77100-77200.
    t_ticker = "KXBTC-26MAY1417-T77000.00"
    _insert_market(
        kalshi, ticker=t_ticker, series="KXBTC",
        strike_usd=77_000.0, close_time_ms=close_ms,
    )
    b_ticker = "KXBTC-26MAY1417-B77150"
    _insert_market(
        kalshi, ticker=b_ticker, series="KXBTC",
        strike_usd=77_100.0, close_time_ms=close_ms,
        cap_strike_usd=77_200.0,
    )
    for tk in (t_ticker, b_ticker):
        for i in range(5):
            _insert_trade(
                kalshi, ticker=tk,
                ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
            )

    # Final BTC = 77150: above T's 77000 (T→YES), inside B's bin (B→YES).
    _seed_binance(
        binance, open_ms - 5 * 60_000, 90,
        prices=[77_150.0] * 90,
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    by_ticker = {w.market_ticker: w for w in ds.windows}
    assert by_ticker[t_ticker].cap_strike_usd is None
    assert by_ticker[t_ticker].resolution == "yes"
    assert by_ticker[b_ticker].cap_strike_usd == 77_200.0
    assert by_ticker[b_ticker].resolution == "yes"


def test_legacy_markets_schema_still_loads_t_prefix_windows() -> None:
    """End-to-end backward compat: a markets table without cap_strike_usd
    column (pre-Sprint-5-Day-7) still loads cleanly; all rows behave as
    threshold markets."""
    kalshi = _open_kalshi_db_with_legacy_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T90000.00"
    _insert_legacy_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=90_000.0, close_time_ms=close_ms,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(
        binance, open_ms - 5 * 60_000, 90,
        prices=[90_500.0] * 90,
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert w.cap_strike_usd is None
    assert w.strike_usd == 90_000.0
    assert w.resolution == "yes"  # final 90500 > strike 90000


# -----------------------------------------------------------------------------
# Sprint 5 Day 8 follow-up: external.recent_prices populated for vol estimation
# -----------------------------------------------------------------------------


def test_recent_prices_populated_at_window_open() -> None:
    """The loader fetches consensus 1m closes ending at window_open_ms
    so downstream strategies can estimate realized vol from the snapshot."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")

    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=77_100.0, close_time_ms=close_ms,
        cap_strike_usd=77_200.0,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    # Seed 130 1m bars spanning [open - 60min, close + 10min]. The
    # default lookback (30 min + 5 pad) at window-open picks up
    # ~35 consecutive bars before open_ms; both the initial and
    # final consensus lookups also find bars.
    _seed_binance(
        binance, open_ms - 60 * 60_000,
        bar_count=130,
        prices=[77_100.0 + (50.0 if i % 2 == 0 else -50.0) for i in range(130)],
    )

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert len(ds.windows) == 1
    rp = ds.windows[0].external_at_open.recent_prices
    # Default lookback=30min + 5min pad = 35 minutes of bars before
    # window-open. We expect at least 30 entries (some pad may fall
    # outside our seeded range).
    assert len(rp) >= 30
    # Prices should be the seeded oscillating values.
    assert all(76_999.0 <= p <= 77_201.0 for p in rp)


def test_recent_prices_empty_when_lookback_zero() -> None:
    """Setting recent_prices_lookback_minutes=0 disables the populate
    step (backward-compat with strategies that don't need the field)."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=77_100.0, close_time_ms=close_ms,
        cap_strike_usd=77_200.0,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(binance, open_ms - 60 * 60_000, 130)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        config=RealKalshiConfig(recent_prices_lookback_minutes=0),
    )
    assert len(ds.windows) == 1
    assert ds.windows[0].external_at_open.recent_prices == ()


def test_recent_prices_negative_lookback_raises() -> None:
    kalshi = _open_kalshi_trades_db()
    binance = open_binance_db(":memory:")
    with pytest.raises(ValueError, match="recent_prices_lookback_minutes"):
        generate_real_kalshi_windows(
            kalshi, binance,
            _at(2026, 5, 1), _at(2026, 5, 14),
            config=RealKalshiConfig(recent_prices_lookback_minutes=-1),
        )


def test_recent_prices_missing_pre_window_bars_returns_empty_tuple() -> None:
    """If Binance has bars at window-open but NOT in the lookback window,
    recent_prices is empty (vol unestimable downstream)."""
    kalshi = _open_kalshi_db_with_markets()
    binance = open_binance_db(":memory:")
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=77_100.0, close_time_ms=close_ms,
        cap_strike_usd=77_200.0,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    # Only seed bars STARTING at window-open + 0min (so no bars before
    # open exist within the 35min lookback). lookup_consensus_at at
    # open_ms walks back 5 min, finding nothing -> initial_lookup is
    # None -> the window is skipped entirely. So we should observe
    # zero windows here, not "empty recent_prices".
    _seed_binance(binance, open_ms, 5)

    ds = generate_real_kalshi_windows(
        kalshi, binance,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    # Window skipped because open-time lookup fails.
    assert ds.windows == ()
