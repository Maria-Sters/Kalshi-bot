"""Kalshi-faithful settlement value from banked BRTI ticks.

Kalshi KXBTC markets settle on the simple average of the final
60 seconds of the CF Benchmarks Bitcoin Real-Time Index (BRTI).
Verified against live market rules 2026-05-20:

  rules_primary:  "If the simple average of the sixty seconds of CF
    Benchmarks' Bitcoin Real-Time Index (BRTI) before 5 PM EDT is
    between <floor>-<cap> at 5 PM EDT ... then the market resolves
    to Yes."
  rules_secondary: "At the last minute before expiration, 60 RTI
    prices are collected. The official and final value is the
    average of these prices."
  settlement_timer_seconds: 60

So the settlement value is the arithmetic mean of the ~60 once-per-
second BRTI prices in the window (close - 60s, close]. Kalshi also
exposes the realized value on the settled market as
`expiration_value` — the validation reference for this computation.

This module turns banked BRTI ticks (from `scripts/capture_brti.py`
-> `data/brti.duckdb`) into that settlement value. It is the precise
replacement for the Binance 1m-close snapshot proxy the paper runner
uses by default.

Caveat: historical BRTI is not freely available (CF Benchmarks is
paid). The only BRTI data we have is what `capture_brti.py` banks
going forward, so this settlement source only works for markets whose
final minute was captured live. When the window is missing or sparse,
callers fall back to the proxy.
"""
from __future__ import annotations

from collections.abc import Sequence

import duckdb

# BRTI publishes ~1 price/sec; a full 60s window has ~60 ticks. Require
# at least this many in the window to trust the average — fewer means a
# capture gap (the banker was down / reconnecting), so the average would
# be unreliable and the caller should fall back to the proxy.
DEFAULT_MIN_TICKS = 30
DEFAULT_WINDOW_SECONDS = 60


def brti_settlement_average(
    ticks: Sequence[tuple[int, float]],
    *,
    close_ms: int,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
    min_ticks: int = DEFAULT_MIN_TICKS,
) -> float | None:
    """Simple mean of BRTI values in the window ``(close_ms - W, close_ms]``.

    Matches Kalshi's settlement rule: the arithmetic average of the
    ~60 one-per-second BRTI prices in the final ``window_seconds`` before
    close. The lower bound is exclusive and the upper bound inclusive so
    a tick landing exactly on ``close_ms`` counts and one exactly
    ``window_seconds`` earlier does not (a 60-element window).

    Args:
        ticks: ``(time_ms, value)`` pairs, any order. Ticks outside the
            window are ignored.
        close_ms: Market close time in epoch ms (the settlement instant).
        window_seconds: Averaging window length (default 60).
        min_ticks: Minimum ticks required inside the window. Below this
            the window is too sparse to trust → returns None.

    Returns:
        The mean BRTI value, or None when fewer than ``min_ticks`` ticks
        fall inside the window.
    """
    lo = close_ms - window_seconds * 1000
    vals = [v for (t, v) in ticks if lo < t <= close_ms]
    if len(vals) < min_ticks:
        return None
    return sum(vals) / len(vals)


def read_brti_window(
    conn: duckdb.DuckDBPyConnection,
    close_ms: int,
    *,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
) -> list[tuple[int, float]]:
    """Read banked BRTI ticks in ``(close_ms - W, close_ms]`` from DuckDB.

    Reads the `brti_ticks` table written by `scripts/capture_brti.py`.
    Returns an empty list if the table doesn't exist (no banking yet).
    """
    lo = close_ms - window_seconds * 1000
    try:
        rows = conn.execute(
            "SELECT time_ms, value FROM brti_ticks "
            "WHERE time_ms > ? AND time_ms <= ? ORDER BY time_ms",
            [lo, close_ms],
        ).fetchall()
    except duckdb.CatalogException:
        return []
    return [(int(t), float(v)) for t, v in rows]


def brti_settlement_from_db(
    conn: duckdb.DuckDBPyConnection,
    close_ms: int,
    *,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
    min_ticks: int = DEFAULT_MIN_TICKS,
) -> float | None:
    """Read the window from `data/brti.duckdb` and average it.

    Convenience wrapper: `read_brti_window` + `brti_settlement_average`.
    Returns None when the table is missing or the window is too sparse.
    """
    ticks = read_brti_window(conn, close_ms, window_seconds=window_seconds)
    return brti_settlement_average(
        ticks, close_ms=close_ms,
        window_seconds=window_seconds, min_ticks=min_ticks,
    )
