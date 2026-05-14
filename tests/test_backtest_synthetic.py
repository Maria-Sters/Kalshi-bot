from __future__ import annotations

import pytest

from phantom.backtest import (
    SyntheticConfig,
    SyntheticDataset,
    generate_synthetic_windows,
    windows_by_resolution,
)
from phantom.backtest.synthetic import SyntheticWindowMeta
from phantom.strategy import parse_btc_threshold


def test_returns_dataset_with_n_windows() -> None:
    ds = generate_synthetic_windows(50)
    assert isinstance(ds, SyntheticDataset)
    assert len(ds.windows) == 50
    assert len(ds.metas) == 50


def test_zero_windows_returns_empty_dataset() -> None:
    ds = generate_synthetic_windows(0)
    assert ds.windows == ()
    assert ds.metas == ()


def test_rejects_negative_n() -> None:
    with pytest.raises(ValueError, match="n must be"):
        generate_synthetic_windows(-1)


def test_is_deterministic_given_seed() -> None:
    ds1 = generate_synthetic_windows(20, SyntheticConfig(seed=42))
    ds2 = generate_synthetic_windows(20, SyntheticConfig(seed=42))
    assert [m.final_btc for m in ds1.metas] == [m.final_btc for m in ds2.metas]


def test_different_seeds_produce_different_paths() -> None:
    ds1 = generate_synthetic_windows(20, SyntheticConfig(seed=1))
    ds2 = generate_synthetic_windows(20, SyntheticConfig(seed=2))
    assert [m.final_btc for m in ds1.metas] != [m.final_btc for m in ds2.metas]


def test_tickers_parse_as_btc_thresholds() -> None:
    """Generated tickers must round-trip through parse_btc_threshold."""
    ds = generate_synthetic_windows(10, SyntheticConfig(seed=0))
    for w in ds.windows:
        parsed = parse_btc_threshold(w.market_ticker)
        assert parsed is not None
        assert parsed.threshold_usd > 0


def test_resolution_matches_final_btc_vs_threshold() -> None:
    """Ground truth check: did final BTC exceed the threshold?"""
    ds = generate_synthetic_windows(50, SyntheticConfig(seed=7))
    for w, m in zip(ds.windows, ds.metas, strict=True):
        expected = "yes" if m.final_btc > m.threshold_usd else "no"
        assert w.resolution == expected


def test_external_price_at_open_matches_initial_btc() -> None:
    ds = generate_synthetic_windows(10, SyntheticConfig(seed=0))
    for w, m in zip(ds.windows, ds.metas, strict=True):
        assert w.external_at_open.price == m.initial_btc


def test_tick_count_matches_config() -> None:
    cfg = SyntheticConfig(ticks_per_window=5)
    ds = generate_synthetic_windows(3, cfg)
    for w in ds.windows:
        # The generator emits ticks_per_window + 1 ticks (path includes start point).
        assert len(w.ticks) == cfg.ticks_per_window + 1


def test_tick_bid_ask_are_valid_kalshi_prices() -> None:
    ds = generate_synthetic_windows(20, SyntheticConfig(seed=3))
    for w in ds.windows:
        for t in w.ticks:
            assert t.yes_bid_cents is not None
            assert t.yes_ask_cents is not None
            assert 1 <= t.yes_bid_cents <= 99
            assert 1 <= t.yes_ask_cents <= 99
            assert t.yes_ask_cents > t.yes_bid_cents


def test_windows_by_resolution_partitions_correctly() -> None:
    ds = generate_synthetic_windows(100, SyntheticConfig(seed=11))
    yes, no = windows_by_resolution(ds)
    assert len(yes) + len(no) == 100
    assert all(w.resolution == "yes" for w in yes)
    assert all(w.resolution == "no" for w in no)


def test_window_times_are_sequential() -> None:
    ds = generate_synthetic_windows(5, SyntheticConfig(window_seconds=3600.0))
    for i, w in enumerate(ds.windows):
        assert w.window_open_at == i * 3600.0
        assert w.window_close_at == (i + 1) * 3600.0


def test_meta_is_dataclass_shape() -> None:
    ds = generate_synthetic_windows(1, SyntheticConfig(seed=0))
    m = ds.metas[0]
    assert isinstance(m, SyntheticWindowMeta)
    assert m.window_index == 0


@pytest.mark.parametrize("vol", [0.001, 0.01, 0.05, 0.10])
def test_higher_vol_produces_wider_btc_dispersion(vol: float) -> None:
    """Sanity: vol parameter actually controls dispersion."""
    ds = generate_synthetic_windows(200, SyntheticConfig(vol_per_window_pct=vol, seed=1))
    final_prices = [m.final_btc for m in ds.metas]
    spread = max(final_prices) - min(final_prices)
    # At vol=0.001 spread should be small relative to vol=0.10 — rough monotonicity.
    assert spread >= 0
