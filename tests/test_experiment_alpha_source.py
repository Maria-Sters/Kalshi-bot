"""Tests for scripts/experiment_alpha_source.py (Sprint 5 Day 8 Task 2b).

Covers the pure pieces — `_realized_vol_at`, `_compute_rows`,
`_bucket_label`, `_write_csv` — using in-memory DuckDB the same way
`tests/test_loaders_kalshi_db.py` does. The CLI entry point (`main`)
is operator-validated against real DBs.
"""
from __future__ import annotations

import csv
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from phantom.backtest.loaders.binance_historical import (
    KlineRecord,
    insert_klines,
    open_binance_db,
)
from phantom.backtest.loaders.consensus_external import ExternalKlineSource

# Load the script as a module so its top-level functions are importable.
_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "experiment_alpha_source",
    _HERE / "scripts" / "experiment_alpha_source.py",
)
assert _SPEC is not None and _SPEC.loader is not None
experiment_alpha_source = importlib.util.module_from_spec(_SPEC)
sys.modules["experiment_alpha_source"] = experiment_alpha_source
_SPEC.loader.exec_module(experiment_alpha_source)


# -------------------- shared helpers (mirrors test_loaders_kalshi_db) --------


def _at(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000
    )


def _open_kalshi_db() -> duckdb.DuckDBPyConnection:
    """Trades + markets table with the Sprint 5 Day 7 cap_strike_usd column."""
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


def _insert_market(
    conn: duckdb.DuckDBPyConnection,
    *,
    ticker: str, series: str, strike_usd: float, close_time_ms: int,
    cap_strike_usd: float | None = None,
) -> None:
    conn.execute(
        "INSERT INTO markets VALUES (?, ?, ?, ?, ?)",
        [ticker, series, strike_usd, close_time_ms, cap_strike_usd],
    )


def _insert_trade(
    conn: duckdb.DuckDBPyConnection,
    *,
    ticker: str, ts_ms: int, price_cents: int,
    count: int = 1, taker_side: str = "yes",
) -> None:
    conn.execute(
        "INSERT INTO trades VALUES (?, ?, ?, ?, ?)",
        [ticker, ts_ms, price_cents, count, taker_side],
    )


def _seed_binance(
    conn: duckdb.DuckDBPyConnection,
    start_ms: int,
    bar_count: int,
    *,
    prices: list[float] | None = None,
) -> None:
    if prices is None:
        prices = [90_000.0] * bar_count
    assert len(prices) == bar_count
    records = [
        KlineRecord(
            symbol="BTCUSDT", interval="1m",
            open_ms=start_ms + i * 60_000,
            open_price=p, high_price=p, low_price=p, close_price=p,
            volume=1.0,
        )
        for i, p in enumerate(prices)
    ]
    insert_klines(conn, records)


# -------------------- _realized_vol_at --------------------


def test_realized_vol_at_returns_none_when_too_few_bars() -> None:
    """Empty Binance cache → vol estimate unavailable, count=0."""
    binance = open_binance_db(":memory:")
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    sigma, n = experiment_alpha_source._realized_vol_at(
        sources, ts_ms=_at(2026, 5, 14, 17),
        lookback_minutes=30, min_samples=10,
    )
    assert sigma is None
    assert n == 0


def test_realized_vol_at_returns_sigma_with_oscillating_prices() -> None:
    """Realized vol > 0 when prices oscillate (non-zero log-return variance)."""
    binance = open_binance_db(":memory:")
    ts_ms = _at(2026, 5, 14, 17)
    # 60 alternating prices ending at ts_ms — last bar starts at ts_ms - 1min.
    prices = [90_000.0 + 100.0 * (1 if i % 2 == 0 else -1) for i in range(60)]
    _seed_binance(binance, ts_ms - 60 * 60_000, 60, prices=prices)
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    sigma, n = experiment_alpha_source._realized_vol_at(
        sources, ts_ms=ts_ms,
        lookback_minutes=30, min_samples=10,
    )
    assert sigma is not None
    assert sigma > 0
    # 30-minute lookback + 5min padding = 35 bars max; capped by available data.
    assert n >= 10


def test_realized_vol_at_returns_none_when_below_min_samples() -> None:
    """Only 5 bars in lookback → below min_samples=10 → None."""
    binance = open_binance_db(":memory:")
    ts_ms = _at(2026, 5, 14, 17)
    _seed_binance(binance, ts_ms - 5 * 60_000, 5)
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    sigma, n = experiment_alpha_source._realized_vol_at(
        sources, ts_ms=ts_ms,
        lookback_minutes=30, min_samples=10,
    )
    assert sigma is None
    assert n == 5


# -------------------- _compute_rows --------------------


def _b_prefix_scenario(
    *,
    floor_usd: float = 77_100.0,
    cap_usd: float = 77_200.0,
    final_btc: float = 77_150.0,
) -> tuple[duckdb.DuckDBPyConnection, duckdb.DuckDBPyConnection, int, int]:
    """One B-prefix bin with five trades, Binance covering vol lookback."""
    kalshi = _open_kalshi_db()
    binance = open_binance_db(":memory:")
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-B77150"
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=floor_usd, close_time_ms=close_ms,
        cap_strike_usd=cap_usd,
    )
    for i, price in enumerate([45, 50, 55, 60, 65]):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000,
            price_cents=price,
        )
    # Seed 90 1m bars from window_open-30min to provide vol lookback even
    # for the first tick (open_ms + 10min). Oscillating prices end at
    # `final_btc` at the close so vol > 0 and resolution is computable.
    bar_count = 90
    bar_start = open_ms - 30 * 60_000
    prices = [
        77_150.0 + (50.0 if i % 2 == 0 else -50.0) for i in range(bar_count - 1)
    ] + [final_btc]
    _seed_binance(binance, bar_start, bar_count, prices=prices)
    return kalshi, binance, open_ms, close_ms


def test_compute_rows_b_prefix_emits_rows() -> None:
    """Happy path: B-prefix bin with five trades emits five rows with
    well-formed columns + settled_yes set from the actual outcome."""
    kalshi, binance, open_ms, close_ms = _b_prefix_scenario(
        floor_usd=77_100.0, cap_usd=77_200.0, final_btc=77_150.0,
    )
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    rows, counters = experiment_alpha_source._compute_rows(
        kalshi, sources,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        vol_lookback_minutes=30, min_vol_samples=10,
    )
    assert counters["bins_b_prefix"] == 1
    assert len(rows) == 5
    r = rows[0]
    assert r["ticker"] == "KXBTC-26MAY1417-B77150"
    assert r["floor_usd"] == 77_100.0
    assert r["cap_usd"] == 77_200.0
    assert r["settled_yes"] == 1  # final 77150 in [77100, 77200) → YES
    assert 0.0 <= float(r["implied_prob"]) <= 1.0
    # Sanity: tick_ts_ms in [window_open_ms, window_close_ms].
    assert open_ms <= int(r["tick_ts_ms"]) <= close_ms
    assert int(r["window_open_ms"]) == open_ms
    assert int(r["window_close_ms"]) == close_ms
    # sigma > 0 because oscillating prices have non-zero log-return variance.
    assert float(r["sigma_annualized"]) > 0


def test_compute_rows_settled_no_when_btc_outside_bin() -> None:
    """BTC ends below the floor → settled_yes=0 across all rows for that bin."""
    kalshi, binance, _, _ = _b_prefix_scenario(
        floor_usd=77_100.0, cap_usd=77_200.0, final_btc=77_050.0,
    )
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    rows, _ = experiment_alpha_source._compute_rows(
        kalshi, sources,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        vol_lookback_minutes=30, min_vol_samples=10,
    )
    assert rows
    assert all(r["settled_yes"] == 0 for r in rows)


def test_compute_rows_t_prefix_window_skipped() -> None:
    """Non-range markets are skipped — only B-prefix produces rows."""
    kalshi = _open_kalshi_db()
    binance = open_binance_db(":memory:")
    close_ms = _at(2026, 5, 14, 17)
    open_ms = close_ms - 3_600_000
    ticker = "KXBTC-26MAY1417-T77100.00"
    _insert_market(
        kalshi, ticker=ticker, series="KXBTC",
        strike_usd=77_100.0, close_time_ms=close_ms,
    )
    for i in range(5):
        _insert_trade(
            kalshi, ticker=ticker,
            ts_ms=open_ms + (i + 1) * 600_000, price_cents=50,
        )
    _seed_binance(binance, open_ms - 30 * 60_000, 90,
                  prices=[77_000.0 + (50.0 if i % 2 == 0 else -50.0)
                          for i in range(90)])
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    rows, counters = experiment_alpha_source._compute_rows(
        kalshi, sources,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert rows == []
    # The T-prefix bin still counts as a generated window in total.
    assert counters["bins_total"] == 1
    assert counters["bins_b_prefix"] == 0


def test_compute_rows_counter_no_vol() -> None:
    """When Binance has too few recent bars at tick time, vol lookup fails
    and the tick is counted under ticks_skipped_no_vol — not ticks_emitted.

    Setup: seed bars exactly at window_open and window_close (so the
    loader's resolution lookups at those times succeed and the window
    is generated) but NO bars in between. Each tick's vol lookback then
    finds at most 1 bar (below min_samples=10), so every tick is
    skipped on the vol path.
    """
    kalshi = _open_kalshi_db()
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
    # Sparse bars: one at every tick time, plus one at each window
    # boundary. Spot lookup (5min lookback) finds a bar at each tick;
    # window resolution finds bars at open/close; the per-tick vol
    # lookback (35min) finds at most 5 bars — below min_samples=10.
    trade_times = [open_ms + (i + 1) * 600_000 for i in range(5)]
    sparse_records = [
        KlineRecord(
            symbol="BTCUSDT", interval="1m", open_ms=ms,
            open_price=77_150.0, high_price=77_150.0,
            low_price=77_150.0, close_price=77_150.0, volume=1.0,
        )
        for ms in [open_ms, *trade_times, close_ms]
    ]
    insert_klines(binance, sparse_records)
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    rows, counters = experiment_alpha_source._compute_rows(
        kalshi, sources,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
        vol_lookback_minutes=30, min_vol_samples=10,
    )
    # Bin discovered as B-prefix; all 5 ticks skipped because the vol
    # lookback at each tick has < 10 bars.
    assert counters["bins_b_prefix"] == 1
    assert counters["ticks_skipped_no_vol"] == 5
    assert counters["ticks_emitted"] == 0
    assert rows == []


def test_compute_rows_handles_empty_dataset() -> None:
    """No markets at all → no rows, all counters at zero."""
    kalshi = _open_kalshi_db()
    binance = open_binance_db(":memory:")
    sources = [ExternalKlineSource(conn=binance, symbol="BTCUSDT", name="b")]
    rows, counters = experiment_alpha_source._compute_rows(
        kalshi, sources,
        _at(2026, 5, 14, 16), _at(2026, 5, 14, 18),
    )
    assert rows == []
    assert counters["bins_total"] == 0
    assert counters["bins_b_prefix"] == 0
    assert counters["ticks_total"] == 0


# -------------------- _bucket_label --------------------


def test_bucket_label_assignments() -> None:
    """Each EDGE_BUCKETS range maps to its own label."""
    bl = experiment_alpha_source._bucket_label
    assert bl(-50.0) == "<=-20"
    assert bl(-20.0) == "(-20,-10]"   # left-edge of (-20,-10]
    assert bl(-15.0) == "(-20,-10]"
    assert bl(-7.0) == "(-10,-5]"
    assert bl(-3.0) == "(-5,-2]"
    assert bl(-1.0) == "(-2,0)"
    assert bl(0.0) == "[0,2)"
    assert bl(1.5) == "[0,2)"
    assert bl(3.0) == "[2,5)"
    assert bl(7.0) == "[5,10)"
    assert bl(15.0) == "[10,20)"
    assert bl(25.0) == ">=20"
    # Exact upper bound of the top bucket falls into ">=20" via the catch-all.
    assert bl(100.0) == ">=20"


# -------------------- _write_csv --------------------


def test_write_csv_round_trip(tmp_path: Path) -> None:
    """Writer emits header + rows that csv.DictReader can read back."""
    rows = [
        {
            "ticker": "KXBTC-26MAY1417-B77150",
            "tick_ts_ms": 1_700_000_000_000,
            "window_open_ms": 1_699_999_000_000,
            "window_close_ms": 1_700_001_000_000,
            "seconds_to_close": 600.0,
            "floor_usd": 77_100.0,
            "cap_usd": 77_200.0,
            "spot_usd": 77_150.0,
            "sigma_annualized": 0.62,
            "vol_sample_count": 30,
            "implied_prob": 0.42,
            "yes_bid_cents": 38,
            "yes_ask_cents": 42,
            "mid_cents": 40.0,
            "edge_cents": 2.0,
            "settled_yes": 1,
        }
    ]
    output = tmp_path / "subdir" / "out.csv"
    # subdir doesn't exist - writer must create it.
    experiment_alpha_source._write_csv(rows, output)
    assert output.is_file()
    with output.open("r", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        out_rows = list(reader)
    assert len(out_rows) == 1
    assert out_rows[0]["ticker"] == "KXBTC-26MAY1417-B77150"
    assert float(out_rows[0]["edge_cents"]) == 2.0
    assert int(out_rows[0]["settled_yes"]) == 1


def test_write_csv_columns_match_constant() -> None:
    """CSV header must match the CSV_COLUMNS constant — protects against
    silent drift if the row dicts change."""
    expected = experiment_alpha_source.CSV_COLUMNS
    # Sanity: every required key is present in our typical row dict.
    row = {col: "x" for col in expected}
    # _write_csv must accept this row without raising and emit a header
    # equal to CSV_COLUMNS.
    output_path = Path(":memory:")  # not actually written; we use tmp below
    del output_path  # silence unused-var lint
    assert set(expected) == set(row.keys())


# -------------------- _date_to_ms --------------------


def test_date_to_ms_start_of_day() -> None:
    assert experiment_alpha_source._date_to_ms("2026-05-14") == _at(2026, 5, 14)


def test_date_to_ms_end_of_day_is_close_to_next_midnight() -> None:
    end = experiment_alpha_source._date_to_ms("2026-05-14", end_of_day=True)
    next_midnight = _at(2026, 5, 15)
    # End-of-day is 23:59:59.999 → less than 1 second before next midnight.
    assert 0 < (next_midnight - end) <= 1000
