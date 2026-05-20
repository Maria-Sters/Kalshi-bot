"""Tests for BRTI 60-second-average settlement value computation."""
from __future__ import annotations

import duckdb

from phantom.sources.brti_settlement import (
    brti_settlement_average,
    brti_settlement_from_db,
    read_brti_window,
)


def _window_ticks(close_ms: int, n: int, *, base: float, step: float = 0.0,
                  spacing_ms: int = 1000) -> list[tuple[int, float]]:
    """n ticks ending at close_ms, one per `spacing_ms`, values base + i*step."""
    # Most recent tick at close_ms, going back in time.
    out = []
    for i in range(n):
        t = close_ms - i * spacing_ms
        out.append((t, base + i * step))
    return out


# -------------------- brti_settlement_average --------------------


def test_average_simple_mean_full_window() -> None:
    close = 1_700_000_060_000
    # 60 ticks all = 77000 in the final 60s.
    ticks = _window_ticks(close, 60, base=77_000.0)
    avg = brti_settlement_average(ticks, close_ms=close)
    assert avg == 77_000.0


def test_average_mean_of_varying_values() -> None:
    close = 1_700_000_060_000
    # 60 ticks: values 77000, 77001, ... 77059 (step 1 going back).
    ticks = _window_ticks(close, 60, base=77_000.0, step=1.0)
    avg = brti_settlement_average(ticks, close_ms=close)
    # mean of 77000..77059 = 77000 + 59/2 = 77029.5
    assert abs(avg - 77_029.5) < 1e-9


def test_average_below_min_ticks_returns_none() -> None:
    close = 1_700_000_060_000
    ticks = _window_ticks(close, 10, base=77_000.0)  # only 10 ticks
    assert brti_settlement_average(ticks, close_ms=close, min_ticks=30) is None


def test_average_empty_returns_none() -> None:
    assert brti_settlement_average([], close_ms=1_700_000_000_000) is None


def test_average_excludes_ticks_outside_window() -> None:
    close = 1_700_000_060_000
    # 40 ticks inside the 60s window (value 100), plus 40 OLD ticks
    # well before the window (value 999) that must be excluded.
    inside = _window_ticks(close, 40, base=100.0)
    outside = [(close - 120_000 - i * 1000, 999.0) for i in range(40)]
    avg = brti_settlement_average(inside + outside, close_ms=close, min_ticks=30)
    assert avg == 100.0  # outside ticks excluded


def test_average_lower_bound_exclusive_upper_inclusive() -> None:
    close = 1_700_000_060_000
    lo = close - 60_000
    # Tick exactly at lo (excluded), tick exactly at close (included),
    # plus enough interior ticks to clear min_ticks.
    interior = [(close - i * 1000, 50.0) for i in range(1, 40)]  # 39 ticks
    ticks = [(lo, 999.0), (close, 50.0), *interior]
    avg = brti_settlement_average(ticks, close_ms=close, min_ticks=30)
    # The lo tick (999) must be excluded; everything else is 50.
    assert avg == 50.0


def test_average_custom_window_seconds() -> None:
    close = 1_700_000_060_000
    # 30s window: only ticks within 30s count.
    inside = [(close - i * 1000, 10.0) for i in range(30)]   # 0..29s back
    older = [(close - 40_000 - i * 1000, 99.0) for i in range(10)]  # >30s back
    avg = brti_settlement_average(
        inside + older, close_ms=close, window_seconds=30, min_ticks=20,
    )
    assert avg == 10.0


# -------------------- read_brti_window + from_db --------------------


def _brti_db() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    conn.execute("""
        CREATE TABLE brti_ticks (
            time_ms BIGINT PRIMARY KEY,
            value DOUBLE NOT NULL,
            received_at_ms BIGINT NOT NULL
        )
    """)
    return conn


def _insert(conn: duckdb.DuckDBPyConnection, rows: list[tuple[int, float]]) -> None:
    conn.executemany(
        "INSERT INTO brti_ticks VALUES (?, ?, ?)",
        [(t, v, t) for t, v in rows],
    )


def test_read_brti_window_filters_to_range() -> None:
    conn = _brti_db()
    close = 1_700_000_060_000
    inside = _window_ticks(close, 50, base=77_000.0)
    outside = [(close - 120_000 - i * 1000, 1.0) for i in range(20)]
    _insert(conn, inside + outside)
    got = read_brti_window(conn, close)
    assert len(got) == 50
    assert all(close - 60_000 < t <= close for t, _ in got)
    # Sorted ascending by time_ms.
    times = [t for t, _ in got]
    assert times == sorted(times)
    conn.close()


def test_read_brti_window_missing_table_returns_empty() -> None:
    conn = duckdb.connect(":memory:")  # no brti_ticks table
    assert read_brti_window(conn, 1_700_000_060_000) == []
    conn.close()


def test_settlement_from_db_end_to_end() -> None:
    conn = _brti_db()
    close = 1_700_000_060_000
    # 60 ticks averaging 76958.22 (Kalshi's real example value).
    _insert(conn, _window_ticks(close, 60, base=76_958.22))
    avg = brti_settlement_from_db(conn, close)
    assert avg is not None
    assert abs(avg - 76_958.22) < 1e-9
    conn.close()


def test_settlement_from_db_sparse_window_returns_none() -> None:
    conn = _brti_db()
    close = 1_700_000_060_000
    _insert(conn, _window_ticks(close, 5, base=77_000.0))  # only 5 ticks
    assert brti_settlement_from_db(conn, close, min_ticks=30) is None
    conn.close()


def test_settlement_from_db_missing_table_returns_none() -> None:
    conn = duckdb.connect(":memory:")
    assert brti_settlement_from_db(conn, 1_700_000_060_000) is None
    conn.close()


def test_settlement_resolves_bin_correctly() -> None:
    """Sanity: an average inside [floor, cap) means YES."""
    conn = _brti_db()
    close = 1_700_000_060_000
    _insert(conn, _window_ticks(close, 60, base=76_958.22))
    avg = brti_settlement_from_db(conn, close)
    assert avg is not None
    floor, cap = 76_750.0, 76_999.99
    settled_yes = floor <= avg < cap
    assert settled_yes is True  # 76958.22 in [76750, 76999.99)
    conn.close()
