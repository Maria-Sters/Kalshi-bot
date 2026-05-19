"""Tests for realized_volatility + log_returns."""
from __future__ import annotations

import math

from phantom.signals.realized_vol import log_returns, realized_volatility

# -------------------- log_returns --------------------


def test_log_returns_empty_short_inputs() -> None:
    assert log_returns([]) == []
    assert log_returns([100.0]) == []


def test_log_returns_two_prices() -> None:
    ret = log_returns([100.0, 110.0])
    assert ret == [math.log(110.0 / 100.0)]


def test_log_returns_skips_non_positive() -> None:
    """A zero / negative price contaminates two adjacent returns;
    we skip the affected pair conservatively."""
    rets = log_returns([100.0, 0.0, 110.0])
    # Both (100, 0) and (0, 110) include the zero -> both skipped.
    assert rets == []


def test_log_returns_skips_only_bad_pairs() -> None:
    """A negative price in the middle skips two returns but the rest survive."""
    rets = log_returns([100.0, 105.0, -50.0, 110.0, 112.0])
    # Valid pairs: (100, 105) and (110, 112). Others involve -50.
    assert len(rets) == 2
    assert rets[0] == math.log(105.0 / 100.0)
    assert rets[1] == math.log(112.0 / 110.0)


# -------------------- realized_volatility --------------------


def test_realized_vol_returns_none_on_short_input() -> None:
    """Below min_samples returns None."""
    assert realized_volatility(
        [100.0, 101.0], interval_seconds=60, min_samples=5,
    ) is None


def test_realized_vol_returns_none_on_zero_variance() -> None:
    """Constant prices have zero variance — unestimable."""
    prices = [100.0] * 20
    assert realized_volatility(prices, interval_seconds=60) is None


def test_realized_vol_returns_none_on_zero_interval() -> None:
    assert realized_volatility([100.0, 101.0, 102.0], interval_seconds=0) is None


def test_realized_vol_annualization_scales_correctly() -> None:
    """Two equal-stdev series at different intervals should annualize
    to different annual vols. 1-min vol of stdev=0.001 vs 60-min vol
    of same stdev: ratio sqrt(60)."""
    # Build a synthetic log-return series with known stdev ~ 0.001
    # by using a deterministic pattern.
    # Returns: alternating +0.001 and -0.001 (stdev = 0.001).
    rets = [0.001 if i % 2 == 0 else -0.001 for i in range(20)]
    # Convert to prices: p_{i+1} = p_i * exp(r_i)
    prices = [100.0]
    for r in rets:
        prices.append(prices[-1] * math.exp(r))

    sigma_1m = realized_volatility(prices, interval_seconds=60)
    sigma_60m = realized_volatility(prices, interval_seconds=3600)
    assert sigma_1m is not None
    assert sigma_60m is not None
    # Same stdev of log-returns, different annualization factor.
    # ratio = sqrt(3600 / 60) = sqrt(60)
    ratio = sigma_1m / sigma_60m
    assert math.isclose(ratio, math.sqrt(60.0), rel_tol=1e-9)


def test_realized_vol_plausible_value_for_btc_minute_data() -> None:
    """Synthetic BTC-like 1-min series: alternating +/-0.001 log-returns.

    For N=60 returns with magnitude m=0.001 and zero mean, the sample
    stdev is m * sqrt(N/(N-1)) ~= 0.001008 (Bessel correction). The
    annualization factor is sqrt(365.25*86400/60) ~= 724.84, so the
    annual vol is ~= 0.731 (73%/yr).
    """
    rets = [0.001 if i % 2 == 0 else -0.001 for i in range(60)]
    prices = [86_000.0]
    for r in rets:
        prices.append(prices[-1] * math.exp(r))
    sigma = realized_volatility(prices, interval_seconds=60)
    assert sigma is not None
    # Expected exactly: 0.001 * sqrt(60/59) * sqrt(year/interval).
    expected = (
        0.001 * math.sqrt(60.0 / 59.0)
        * math.sqrt(365.25 * 86400 / 60)
    )
    assert math.isclose(sigma, expected, rel_tol=1e-9)
    # Sanity: plausible BTC vol range (high-volatility regime).
    assert 0.65 < sigma < 0.80
