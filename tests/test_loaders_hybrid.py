"""Sprint 3 Day 3 — hybrid window generator tests.

Verifies that `generate_hybrid_windows` correctly:
  - Reads from an in-memory Binance cache, slices into windows
  - Skips windows with insufficient source coverage
  - Picks thresholds deterministically by seed
  - Synthesizes a Kalshi book that respects bid/ask invariants
  - Derives resolution from real close vs threshold
  - Preserves real UTC timestamps (so Day 9 cohort labels are meaningful)
  - Produces BacktestWindows the existing harness can replay
"""
from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from phantom.backtest import (
    HybridConfig,
    HybridDataset,
    SweepConfig,
    generate_hybrid_windows,
    run_backtest,
)
from phantom.backtest.loaders import (
    KlineRecord,
    insert_klines,
    open_binance_db,
)

# -------------------- helpers --------------------

def _at(year: int, month: int, day: int, hour: int = 0) -> int:
    """UTC epoch *milliseconds* for a calendar moment."""
    return int(
        datetime(year, month, day, hour, tzinfo=UTC).timestamp() * 1000
    )


def _make_bars(
    start_ms: int,
    count: int,
    prices: list[float] | None = None,
    *,
    symbol: str = "BTCUSDT",
    interval: str = "1m",
    step_ms: int = 60_000,
) -> list[KlineRecord]:
    """Build a list of consecutive KlineRecord starting at start_ms.

    `prices` is the list of close prices (one per bar). If None, all
    bars are flat at 90_000.0. OHLC are all set to the same value to keep
    the test invariants simple.
    """
    if prices is None:
        prices = [90_000.0] * count
    if len(prices) != count:
        raise ValueError(f"prices length {len(prices)} != count {count}")
    return [
        KlineRecord(
            symbol=symbol, interval=interval,
            open_ms=start_ms + i * step_ms,
            open_price=p, high_price=p, low_price=p, close_price=p,
            volume=1.0,
        )
        for i, p in enumerate(prices)
    ]


def _in_memory_db():
    return open_binance_db(":memory:")


# -------------------- empty / sparse data --------------------

def test_empty_cache_produces_empty_dataset() -> None:
    conn = _in_memory_db()
    ds = generate_hybrid_windows(conn, _at(2026, 1, 1), _at(2026, 1, 2))
    assert isinstance(ds, HybridDataset)
    assert ds.windows == ()
    assert ds.metas == ()


def test_inverted_range_raises_value_error() -> None:
    conn = _in_memory_db()
    with pytest.raises(ValueError, match=">"):
        generate_hybrid_windows(conn, _at(2026, 1, 2), _at(2026, 1, 1))


def test_window_with_insufficient_bars_is_skipped() -> None:
    """Window needs ticks_per_window + 1 bars; fewer = skip silently."""
    conn = _in_memory_db()
    # Only 5 bars in a 60-bar window; ticks_per_window=10 needs 11.
    insert_klines(conn, _make_bars(_at(2026, 1, 1), 5))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 1), _at(2026, 1, 1, 1),
        config=HybridConfig(seed=0, ticks_per_window=10),
    )
    assert ds.windows == ()


def test_skipped_window_does_not_block_subsequent_windows() -> None:
    """If window N is too sparse, cursor still advances to window N+1."""
    conn = _in_memory_db()
    # 1st hour: only 3 bars (sparse). 2nd hour: full 60 bars.
    insert_klines(conn, _make_bars(_at(2026, 1, 1), 3))
    insert_klines(conn, _make_bars(_at(2026, 1, 1, 1), 60))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 1), _at(2026, 1, 1, 2),
        config=HybridConfig(seed=0, ticks_per_window=10),
    )
    assert len(ds.windows) == 1
    # The window we got is the SECOND hour (sparse first hour was skipped).
    assert ds.windows[0].window_open_at == _at(2026, 1, 1, 1) / 1000.0


def test_bad_config_values_raise() -> None:
    conn = _in_memory_db()
    with pytest.raises(ValueError, match="window_seconds"):
        generate_hybrid_windows(
            conn, _at(2026, 1, 1), _at(2026, 1, 1, 1),
            config=HybridConfig(window_seconds=0),
        )
    with pytest.raises(ValueError, match="ticks_per_window"):
        generate_hybrid_windows(
            conn, _at(2026, 1, 1), _at(2026, 1, 1, 1),
            config=HybridConfig(ticks_per_window=0),
        )


# -------------------- happy path --------------------

def test_happy_path_produces_window_with_expected_shape() -> None:
    """60 bars in a 1-hour window with ticks_per_window=10 → 1 window, 11 ticks."""
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=42, ticks_per_window=10),
    )
    assert len(ds.windows) == 1
    w = ds.windows[0]
    assert len(w.ticks) == 11  # ticks_per_window + 1
    assert w.window_open_at == _at(2026, 1, 5) / 1000.0
    assert w.window_close_at == _at(2026, 1, 5, 1) / 1000.0
    assert w.resolution in ("yes", "no")
    # External snapshot reflects real Binance price.
    assert w.external_at_open.price == 90_000.0


def test_multiple_consecutive_windows() -> None:
    """3 hours of data → 3 windows."""
    conn = _in_memory_db()
    # 180 minutes = 3 hours of 1m bars.
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 180))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 3),
        config=HybridConfig(seed=0, ticks_per_window=10),
    )
    assert len(ds.windows) == 3
    # Windows are contiguous in time, no overlap.
    assert ds.windows[0].window_close_at == ds.windows[1].window_open_at
    assert ds.windows[1].window_close_at == ds.windows[2].window_open_at


# -------------------- determinism & threshold --------------------

def test_same_seed_produces_identical_thresholds() -> None:
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=[91_000.0] * 60))
    ds1 = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=7),
    )
    ds2 = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=7),
    )
    assert ds1.metas[0].threshold_usd == ds2.metas[0].threshold_usd


def test_different_seeds_produce_different_thresholds() -> None:
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=[91_000.0] * 60))
    ds1 = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=1),
    )
    ds2 = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=2),
    )
    # With prices all flat at 91000 and threshold_drift_pct=0.01, both
    # thresholds are in [90090, 91910] — almost-surely different.
    assert ds1.metas[0].threshold_usd != ds2.metas[0].threshold_usd


def test_threshold_within_drift_band() -> None:
    """Threshold must land within ±threshold_drift_pct of initial BTC."""
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=[90_000.0] * 60))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=42, threshold_drift_pct=0.02),
    )
    meta = ds.metas[0]
    assert 90_000.0 * 0.98 <= meta.threshold_usd <= 90_000.0 * 1.02


# -------------------- resolution truth --------------------

def test_resolution_yes_when_btc_rises_above_threshold() -> None:
    """Construct a path where final BTC is clearly above threshold."""
    conn = _in_memory_db()
    # Rising price: starts at 80k, ends at 100k. Threshold drift max ±1% of
    # 80k = [79.2k, 80.8k] — well below 100k → resolution must be "yes".
    prices = [80_000.0 + i * (20_000.0 / 59) for i in range(60)]
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=prices))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=0, threshold_drift_pct=0.01),
    )
    assert ds.metas[0].resolution == "yes"
    assert ds.windows[0].resolution == "yes"


def test_resolution_no_when_btc_falls_below_threshold() -> None:
    """Path with final BTC clearly below threshold → resolution = no."""
    conn = _in_memory_db()
    # Falling price 100k -> 80k. Threshold near 100k start → final < threshold.
    prices = [100_000.0 - i * (20_000.0 / 59) for i in range(60)]
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=prices))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=0, threshold_drift_pct=0.01),
    )
    assert ds.metas[0].resolution == "no"
    assert ds.windows[0].resolution == "no"


# -------------------- ticker format --------------------

def test_ticker_format_matches_kalshi_convention() -> None:
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 5, 14, 17), 60, prices=[90_000.0] * 60))
    ds = generate_hybrid_windows(
        conn, _at(2026, 5, 14, 17), _at(2026, 5, 14, 18),
        config=HybridConfig(seed=0),
    )
    t = ds.windows[0].market_ticker
    # KXBTC-{YY}{MMM}{DD}{HH}-T{threshold:.2f} all uppercase.
    assert re.fullmatch(r"KXBTC-26MAY1417-T\d+\.\d{2}", t), f"unexpected ticker: {t}"


def test_ticker_threshold_reflects_meta() -> None:
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=[90_000.0] * 60))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=42),
    )
    meta = ds.metas[0]
    threshold_str = f"{meta.threshold_usd:.2f}"
    assert ds.windows[0].market_ticker.endswith(f"T{threshold_str}")


# -------------------- tick invariants --------------------

def test_tick_bid_ask_valid() -> None:
    """Every TickPoint has bid < ask and both in [1, 99]."""
    conn = _in_memory_db()
    prices = [90_000.0 + (i % 7 - 3) * 100 for i in range(60)]  # mild noise
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=prices))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=0, spread_noise_cents=3),
    )
    for tick in ds.windows[0].ticks:
        assert 1 <= tick.yes_bid_cents <= 99
        assert 1 <= tick.yes_ask_cents <= 99
        assert tick.yes_bid_cents < tick.yes_ask_cents


def test_tick_timestamps_preserve_real_utc() -> None:
    """First tick is at window_open_at; last tick is at window_close_at.

    Critical for Day 9 cohort analysis — hour-of-day labels on real
    data must be the real UTC hour, not 1970-anchored.
    """
    conn = _in_memory_db()
    open_ms = _at(2026, 5, 14, 17)  # 17:00 UTC on May 14 2026
    close_ms = _at(2026, 5, 14, 18)
    insert_klines(conn, _make_bars(open_ms, 60, prices=[90_000.0] * 60))
    ds = generate_hybrid_windows(
        conn, open_ms, close_ms,
        config=HybridConfig(seed=0, ticks_per_window=10),
    )
    ticks = ds.windows[0].ticks
    assert ticks[0].ts == open_ms / 1000.0
    assert ticks[-1].ts == close_ms / 1000.0
    # Real UTC reconstruction:
    first_dt = datetime.fromtimestamp(ticks[0].ts, tz=UTC)
    assert first_dt.hour == 17
    assert first_dt.year == 2026


def test_tick_sequence_numbers_are_increasing() -> None:
    conn = _in_memory_db()
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=0),
    )
    seqs = [t.sequence for t in ds.windows[0].ticks]
    assert seqs == sorted(seqs)
    assert seqs[0] == 1


# -------------------- harness integration --------------------

def test_hybrid_windows_run_through_existing_harness() -> None:
    """Drop hybrid windows into Sprint 2's run_backtest unchanged.

    Sanity check: no shape mismatch with the harness. We expect zero or
    more trades; we don't assert profitability — we assert the wiring
    works.
    """
    conn = _in_memory_db()
    # 3 hours of data with mildly trending price → strategy may or may
    # not enter. Goal is no exceptions, not profit.
    prices = [90_000.0 + i * 5.0 for i in range(180)]
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 180, prices=prices))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 3),
        config=HybridConfig(seed=0, ticks_per_window=10),
    )
    assert len(ds.windows) == 3
    cfg = SweepConfig(min_external_margin_pct=0.001, confidence_slope=25.0)
    result = run_backtest(ds.windows, strategy_factory=cfg.make_strategy)
    assert result.windows_replayed == 3
    # PnL/trade-count assertions are out of scope; we only verify the
    # harness consumes hybrid windows without raising.
    assert result.trade_count >= 0


def test_hybrid_external_at_open_uses_first_resampled_price() -> None:
    """external_at_open.price == initial bar's close (first sample)."""
    conn = _in_memory_db()
    prices = [80_000.0] + [90_000.0] * 59
    insert_klines(conn, _make_bars(_at(2026, 1, 5), 60, prices=prices))
    ds = generate_hybrid_windows(
        conn, _at(2026, 1, 5), _at(2026, 1, 5, 1),
        config=HybridConfig(seed=0),
    )
    # First sample is bar 0's close = 80_000.0.
    assert ds.windows[0].external_at_open.price == 80_000.0
    assert ds.metas[0].initial_btc == 80_000.0
