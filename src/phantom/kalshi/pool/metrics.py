"""EMA helpers for per-connection latency and jitter tracking.

A connection has two paired EMAs:
  inter_tick_ema_seconds  : exponentially-weighted average of inter-tick intervals.
                            Low value = fast feed; high value = sluggish.
  jitter_ema_seconds      : EMA of |interval - inter_tick_ema|.
                            Low value = consistent feed; high value = bursty/erratic.

The reaper culls connections with the worst jitter EMA first — a connection
that delivers ticks at 100ms±5ms is better than 50ms±200ms even though the
mean is slower.

Alpha = 0.2 is a moderate smoothing factor: recent samples weighted ~5x
more than samples from 5 windows ago. Tunable per PoolConfig.
"""
from __future__ import annotations

from phantom.kalshi.pool.conn import ConnectionState

DEFAULT_ALPHA = 0.2


def update_ema(prev: float | None, value: float, alpha: float = DEFAULT_ALPHA) -> float:
    """Single-sample EMA update.

    Returns `value` unchanged when `prev` is None (first sample). Otherwise
    returns `alpha * value + (1 - alpha) * prev`.
    """
    if prev is None:
        return value
    return alpha * value + (1.0 - alpha) * prev


def record_tick(
    state: ConnectionState, now: float, alpha: float = DEFAULT_ALPHA
) -> None:
    """Update a connection's latency and jitter EMAs given a new tick at `now`.

    Mutates `state`. Safe to call from a single-threaded asyncio task.

    On the very first tick (no `last_tick_at`), only sets `last_tick_at`;
    intervals are undefined for n<2 samples. On the second tick, sets
    `inter_tick_ema_seconds` to the interval but leaves `jitter_ema_seconds`
    None because deviation needs a baseline EMA. Both EMAs are populated
    from the third tick onward.
    """
    if state.last_tick_at is None:
        state.last_tick_at = now
        return

    interval = now - state.last_tick_at
    prev_ema = state.inter_tick_ema_seconds
    state.inter_tick_ema_seconds = update_ema(prev_ema, interval, alpha)

    if prev_ema is not None:
        deviation = abs(interval - prev_ema)
        state.jitter_ema_seconds = update_ema(
            state.jitter_ema_seconds, deviation, alpha
        )

    state.last_tick_at = now
