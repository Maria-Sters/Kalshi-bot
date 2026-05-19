"""Realized-volatility estimator for short-horizon BTC pricing.

Sprint 5 Day 7 Task 3. The bin-probability model needs an annualized
volatility input. For short-horizon (~15 min) BTC predictions, the
implied vol from BTC options markets is one option but adds an
external dependency. A simpler and more transparent input is recent
realized vol from kline data.

For backtest:
  - Use the last N minutes of 1-min close prices from the consensus
    external (Binance + Coinbase), compute log-returns, scale to
    annualized vol via sqrt(seconds_per_year / interval_seconds).

For live trading:
  - Either compute the same statistic from live BRTI ticks or fall
    back to the most-recent consensus external bars.

This module provides pure functions; consumers fetch the data.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from itertools import pairwise

_SECONDS_PER_YEAR = 365.25 * 86400.0


def log_returns(prices: Sequence[float]) -> list[float]:
    """Compute log-returns from a sequence of consecutive prices.

    Returns a list of length len(prices) - 1. Skips entries where
    either neighbor is non-positive (log undefined). Returns empty
    list if input has fewer than 2 valid consecutive prices.
    """
    if len(prices) < 2:
        return []
    out: list[float] = []
    for a, b in pairwise(prices):
        if a <= 0 or b <= 0:
            continue
        out.append(math.log(b / a))
    return out


def realized_volatility(
    prices: Sequence[float],
    *,
    interval_seconds: float,
    min_samples: int = 5,
) -> float | None:
    """Annualized realized log-return vol from evenly-spaced prices.

    Args:
        prices: Sequence of price observations, evenly spaced by
            `interval_seconds`. The function assumes uniform spacing -
            do not pass a sparse / irregular series.
        interval_seconds: Seconds between consecutive prices.
        min_samples: Floor on log-return count. With fewer samples
            the stdev estimate is unreliable; we return None instead.

    Returns:
        Annualized volatility (e.g., 0.60 = 60% / year) or None when
        the input lacks enough samples or has zero variance.

    Annualization assumes a Julian year (365.25 * 86400 seconds).
    The scaling is: sigma_annual = sigma_period * sqrt(year / period).
    """
    if interval_seconds <= 0:
        return None
    rets = log_returns(prices)
    if len(rets) < min_samples:
        return None

    mean = sum(rets) / len(rets)
    sq_dev = sum((r - mean) ** 2 for r in rets)
    # Sample stdev (N-1 in denominator). Returns vary from the realized
    # mean, not the unknown population mean.
    variance = sq_dev / (len(rets) - 1)
    if variance <= 0:
        return None
    sigma_period = math.sqrt(variance)

    # Annualize: sigma_annual = sigma_period * sqrt(year / period)
    scale = math.sqrt(_SECONDS_PER_YEAR / interval_seconds)
    return sigma_period * scale
