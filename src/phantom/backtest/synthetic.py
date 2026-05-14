"""Synthetic BacktestWindow generator.

Produces deterministic, reproducible windows for unit tests and the
Day 8 sweep's smoke run. Until Sprint 1's recorder + backfill have
accumulated real data, this is how we exercise the sweep pipeline.

The generator's "physics" is intentionally simple — directional drift
plus Gaussian noise, resolution determined by whether the final BTC
price is above the ticker's threshold. Sprint 3 will replace this
with a real DuckDB / Parquet loader.
"""
from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from phantom.backtest.harness import BacktestWindow, TickPoint
from phantom.strategy.view import ExternalSnapshot


@dataclass(frozen=True, slots=True)
class SyntheticConfig:
    """Controls the distribution of generated windows."""
    # BTC price model
    initial_btc_usd: float = 90_000.0
    drift_per_window_pct: float = 0.0      # mean log-return per window
    vol_per_window_pct: float = 0.02       # stdev of log-return per window
    # Window timing
    window_seconds: float = 3600.0
    ticks_per_window: int = 10
    # Kalshi book
    base_spread_cents: int = 1
    spread_noise_cents: int = 0            # 0 = constant spread
    # Confidence the strategy SHOULD see — driven by threshold distance + noise
    threshold_drift_pct: float = 0.01      # how far thresholds drift from BTC
    seed: int = 0


@dataclass(frozen=True, slots=True)
class SyntheticWindowMeta:
    """Per-window ground truth from the generator (useful for diagnostics)."""
    window_index: int
    initial_btc: float
    final_btc: float
    threshold_usd: float
    resolution: Literal["yes", "no"]


@dataclass(frozen=True, slots=True)
class SyntheticDataset:
    """A bundle of generated windows + their ground-truth metadata."""
    windows: tuple[BacktestWindow, ...]
    metas: tuple[SyntheticWindowMeta, ...] = field(default_factory=tuple)


def generate_synthetic_windows(
    n: int,
    config: SyntheticConfig | None = None,
) -> SyntheticDataset:
    """Generate `n` BacktestWindows + their ground-truth metas.

    Reproducible given the same `config.seed`. The BTC path follows a
    simple geometric random walk; the resolution is determined by
    whether the final BTC price exceeds the ticker's threshold.
    """
    if n < 0:
        raise ValueError(f"n must be >=0, got {n}")
    cfg = config or SyntheticConfig()
    rng = random.Random(cfg.seed)

    windows: list[BacktestWindow] = []
    metas: list[SyntheticWindowMeta] = []
    btc = cfg.initial_btc_usd

    for i in range(n):
        # 1. Build the per-window threshold near current BTC.
        threshold_offset_pct = rng.uniform(
            -cfg.threshold_drift_pct, cfg.threshold_drift_pct,
        )
        threshold = btc * (1.0 + threshold_offset_pct)
        # Round to two decimals so the ticker parser likes it.
        threshold = round(threshold, 2)
        ticker = f"KXBTC-26MAY{i:02d}17-T{threshold:.2f}"

        # 2. Simulate the BTC path over the window — log-return per tick.
        tick_log_return = cfg.drift_per_window_pct / cfg.ticks_per_window
        tick_vol = cfg.vol_per_window_pct / (cfg.ticks_per_window ** 0.5)
        path = [btc]
        for _ in range(cfg.ticks_per_window):
            r = rng.gauss(tick_log_return, tick_vol)
            path.append(path[-1] * (1.0 + r))
        final_btc = path[-1]

        # 3. Translate BTC path into Kalshi book ticks. We use a tanh-like
        # mapping: when BTC is above threshold, the YES mid drifts toward
        # 100c; below, toward 0c. Slope is intentionally moderate so the
        # strategy actually has some margin for noise to fight against.
        ticks: list[TickPoint] = []
        for tick_idx, price in enumerate(path):
            margin = (price - threshold) / threshold
            # Mid in [10, 90] cents to leave room for spread + skips.
            mid_signal = 50.0 + max(-40.0, min(40.0, margin * 1000.0))
            spread = cfg.base_spread_cents + (
                rng.randint(0, cfg.spread_noise_cents)
                if cfg.spread_noise_cents > 0 else 0
            )
            bid = round(mid_signal - spread / 2.0)
            ask = bid + spread
            bid = max(1, min(99, bid))
            ask = max(bid + 1, min(99, ask))
            ts = i * cfg.window_seconds + tick_idx * (
                cfg.window_seconds / cfg.ticks_per_window
            )
            ticks.append(TickPoint(
                ts=ts, yes_bid_cents=bid, yes_ask_cents=ask, sequence=tick_idx + 1,
            ))

        # 4. External price = initial BTC (what the strategy reads at WindowOpen).
        external = ExternalSnapshot(
            price=btc, ts=i * cfg.window_seconds, recent_prices=(),
            disagreement_bps=0, healthy=True,
        )

        # 5. Resolution: did final BTC exceed threshold?
        resolution: Literal["yes", "no"] = "yes" if final_btc > threshold else "no"

        windows.append(BacktestWindow(
            market_ticker=ticker,
            window_open_at=i * cfg.window_seconds,
            window_close_at=(i + 1) * cfg.window_seconds,
            ticks=tuple(ticks),
            external_at_open=external,
            resolution=resolution,
        ))
        metas.append(SyntheticWindowMeta(
            window_index=i,
            initial_btc=btc,
            final_btc=final_btc,
            threshold_usd=threshold,
            resolution=resolution,
        ))

        btc = final_btc  # carry BTC across windows

    return SyntheticDataset(
        windows=tuple(windows), metas=tuple(metas),
    )


def windows_by_resolution(
    dataset: SyntheticDataset,
) -> tuple[Sequence[BacktestWindow], Sequence[BacktestWindow]]:
    """Split a dataset's windows by their ground-truth resolution."""
    yes = [w for w in dataset.windows if w.resolution == "yes"]
    no = [w for w in dataset.windows if w.resolution == "no"]
    return yes, no
