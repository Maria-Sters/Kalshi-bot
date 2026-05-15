"""Hybrid window generator — real BTC prices + synthesized Kalshi book.

Sprint 3 Day 3. Replaces the random-walk BTC path from `synthetic.py`
with real prices pulled from `binance_historical.py`'s local DuckDB
cache. The Kalshi orderbook synthesis (tanh-clipped mid from
BTC-vs-threshold) is the same as Sprint 2's synthetic path — only the
underlying BTC trajectory changes.

Key wins over pure synthetic:
  - Real BTC microstructure (jumps, gaps, fat tails the GRW doesn't model)
  - Real UTC timestamps → Day 9's cohort analysis becomes meaningful
    (real hours-of-day, real weekday/weekend) rather than 1970-anchored
  - Determinism preserved via `seed` for threshold/spread randomness;
    BTC path is whatever Binance recorded

Key caveats carried forward:
  - The Kalshi book is still synthesized, NOT real Kalshi data. The
    proper bid/ask from Sprint 1's recorder is Sprint 4 work.
  - Resolution is derived from real BTC close vs threshold, not from
    Kalshi's settled-market truth. Sprint 4+ reconciliation will tell
    us how close this approximation is.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import duckdb

from phantom.backtest.harness import BacktestWindow, TickPoint
from phantom.backtest.loaders.binance_historical import (
    DEFAULT_INTERVAL,
    read_klines,
)
from phantom.strategy.view import ExternalSnapshot

# -------------------- config + meta types --------------------

@dataclass(frozen=True, slots=True)
class HybridConfig:
    """Controls the hybrid window generator.

    `window_seconds` matches Kalshi KXBTC hourly events by default.
    `ticks_per_window` produces (ticks_per_window + 1) TickPoints per
    window — same convention as `synthetic.SyntheticConfig`.

    Threshold offset and spread noise use a seeded RNG so the same
    Binance cache + same seed always produces the same windows.
    """
    window_seconds: int = 3600
    ticks_per_window: int = 10
    base_spread_cents: int = 1
    spread_noise_cents: int = 0
    threshold_drift_pct: float = 0.01
    seed: int = 0
    symbol: str = "BTCUSDT"
    interval: str = DEFAULT_INTERVAL  # underlying kline interval


@dataclass(frozen=True, slots=True)
class HybridWindowMeta:
    """Per-window ground-truth + diagnostics from the generator."""
    window_index: int
    window_open_ms: int
    window_close_ms: int
    initial_btc: float
    final_btc: float
    threshold_usd: float
    resolution: Literal["yes", "no"]
    n_source_bars: int  # how many 1m bars covered this window


@dataclass(frozen=True, slots=True)
class HybridDataset:
    """A bundle of generated windows + their per-window metadata."""
    windows: tuple[BacktestWindow, ...]
    metas: tuple[HybridWindowMeta, ...] = field(default_factory=tuple)


# -------------------- price resampling --------------------

def _resample_prices(
    close_prices: list[float],
    n_samples: int,
) -> list[float]:
    """Return `n_samples` evenly-distributed close prices from the input.

    Uses linear index interpolation; if `len(close_prices)` < `n_samples`,
    returns the empty list (caller skips the window). The first and last
    samples always match the input boundaries.
    """
    m = len(close_prices)
    if m < n_samples or n_samples < 2:
        return []
    last = m - 1
    indices = [round(i * last / (n_samples - 1)) for i in range(n_samples)]
    return [close_prices[i] for i in indices]


def _build_kalshi_book(
    btc_path: list[float],
    threshold_usd: float,
    window_open_ms: int,
    window_close_ms: int,
    cfg: HybridConfig,
    rng: random.Random,
) -> tuple[TickPoint, ...]:
    """Synthesize Kalshi bid/ask ticks from a BTC path + threshold.

    Same tanh-style clipped-mid logic as `synthetic.generate_synthetic_windows`:
    mid drifts toward 100c when BTC is above threshold, toward 0c below.
    """
    n_ticks = len(btc_path)
    if n_ticks < 2:
        return ()
    span_ms = window_close_ms - window_open_ms
    ticks: list[TickPoint] = []
    for idx, price in enumerate(btc_path):
        margin = (price - threshold_usd) / threshold_usd
        mid_signal = 50.0 + max(-40.0, min(40.0, margin * 1000.0))
        spread = cfg.base_spread_cents + (
            rng.randint(0, cfg.spread_noise_cents)
            if cfg.spread_noise_cents > 0 else 0
        )
        bid = round(mid_signal - spread / 2.0)
        ask = bid + spread
        bid = max(1, min(99, bid))
        ask = max(bid + 1, min(99, ask))
        ts_ms = window_open_ms + (idx * span_ms) // (n_ticks - 1)
        ticks.append(TickPoint(
            ts=ts_ms / 1000.0,
            yes_bid_cents=bid,
            yes_ask_cents=ask,
            sequence=idx + 1,
        ))
    return tuple(ticks)


# -------------------- ticker formatting --------------------

def _format_ticker(window_open_ms: int, threshold_usd: float) -> str:
    """Build a KXBTC-style ticker name from a real timestamp.

    Format: `KXBTC-{YY}{MMM}{DD}{HH}-T{threshold:.2f}` — matches the
    Sprint 2 synthetic format. Day-of-month is two digits, month is the
    three-letter uppercase abbreviation, hour is two digits UTC.
    """
    dt = datetime.fromtimestamp(window_open_ms / 1000, tz=UTC)
    return f"KXBTC-{dt:%y%b%d%H}-T{threshold_usd:.2f}".upper()


# -------------------- main generator --------------------

def generate_hybrid_windows(
    conn: duckdb.DuckDBPyConnection,
    start_ms: int,
    end_ms: int,
    *,
    config: HybridConfig | None = None,
) -> HybridDataset:
    """Slice [start_ms, end_ms] into windows; build BacktestWindow per slice.

    Reads 1-minute bars from the Binance cache for each window, resamples
    to `ticks_per_window + 1` evenly-spaced prices, picks a threshold near
    the initial BTC price (seeded), synthesizes Kalshi book ticks, derives
    resolution from final BTC vs threshold.

    Windows with insufficient source data (fewer than ticks_per_window + 1
    bars in the cache) are skipped silently. The returned dataset only
    contains windows that had usable price coverage.
    """
    if start_ms > end_ms:
        raise ValueError(f"start_ms ({start_ms}) > end_ms ({end_ms})")
    cfg = config or HybridConfig()
    if cfg.window_seconds <= 0:
        raise ValueError(f"window_seconds must be >0, got {cfg.window_seconds}")
    if cfg.ticks_per_window < 1:
        raise ValueError(
            f"ticks_per_window must be >=1, got {cfg.ticks_per_window}"
        )

    rng = random.Random(cfg.seed)
    window_ms = cfg.window_seconds * 1000
    n_samples = cfg.ticks_per_window + 1

    windows: list[BacktestWindow] = []
    metas: list[HybridWindowMeta] = []
    cursor = start_ms
    while cursor + window_ms <= end_ms:
        window_open_ms = cursor
        window_close_ms = cursor + window_ms

        # Read source bars covering this window from the cache.
        bars = read_klines(
            conn, cfg.symbol,
            window_open_ms, window_close_ms,
            interval=cfg.interval,
        )
        cursor += window_ms

        # Resample to evenly-spaced closes; skip if too sparse.
        if len(bars) < n_samples:
            continue
        close_prices = [b.close_price for b in bars]
        btc_path = _resample_prices(close_prices, n_samples)
        if not btc_path:
            continue

        initial_btc = btc_path[0]
        final_btc = btc_path[-1]

        # Pick threshold near initial BTC (seeded, reproducible).
        offset_pct = rng.uniform(
            -cfg.threshold_drift_pct, cfg.threshold_drift_pct,
        )
        threshold = round(initial_btc * (1.0 + offset_pct), 2)

        ticks = _build_kalshi_book(
            btc_path, threshold, window_open_ms, window_close_ms, cfg, rng,
        )

        external = ExternalSnapshot(
            price=initial_btc,
            ts=window_open_ms / 1000.0,
            recent_prices=(),
            disagreement_bps=0,
            healthy=True,
        )
        resolution: Literal["yes", "no"] = "yes" if final_btc > threshold else "no"
        ticker = _format_ticker(window_open_ms, threshold)

        windows.append(BacktestWindow(
            market_ticker=ticker,
            window_open_at=window_open_ms / 1000.0,
            window_close_at=window_close_ms / 1000.0,
            ticks=ticks,
            external_at_open=external,
            resolution=resolution,
        ))
        metas.append(HybridWindowMeta(
            window_index=len(windows) - 1,
            window_open_ms=window_open_ms,
            window_close_ms=window_close_ms,
            initial_btc=initial_btc,
            final_btc=final_btc,
            threshold_usd=threshold,
            resolution=resolution,
            n_source_bars=len(bars),
        ))

    return HybridDataset(windows=tuple(windows), metas=tuple(metas))
