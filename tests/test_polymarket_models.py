"""Tests for polymarket_swarm.models (the pipeline data contract)."""
from __future__ import annotations

import pytest

from polymarket_swarm.models import (
    BinaryMarket,
    MarketContext,
    MarketIntelligence,
    SwarmConfig,
)


def test_swarm_config_default_uncertainty_band() -> None:
    c = SwarmConfig()
    assert c.min_yes_price == 0.15
    assert c.max_yes_price == 0.85
    assert c.scan_limit == 200      # page size to scan, > max_markets
    assert c.max_markets == 25
    assert c.topic is None          # no niche filter by default


def test_swarm_config_rejects_invalid_scan_and_max() -> None:
    with pytest.raises(ValueError, match="scan_limit"):
        SwarmConfig(scan_limit=0)
    with pytest.raises(ValueError, match="max_markets"):
        SwarmConfig(max_markets=0)


def test_swarm_config_rejects_invalid_band() -> None:
    with pytest.raises(ValueError, match="band"):
        SwarmConfig(min_yes_price=0.9, max_yes_price=0.1)  # inverted
    with pytest.raises(ValueError, match="band"):
        SwarmConfig(min_yes_price=-0.1, max_yes_price=0.5)  # below 0
    with pytest.raises(ValueError, match="band"):
        SwarmConfig(min_yes_price=0.5, max_yes_price=1.5)  # above 1


def test_swarm_config_accepts_full_band() -> None:
    c = SwarmConfig(min_yes_price=0.0, max_yes_price=1.0)
    assert c.min_yes_price == 0.0
    assert c.max_yes_price == 1.0


def test_binary_market_implied_probability_is_yes_price() -> None:
    m = BinaryMarket(
        market_id="1", question="q", slug="s",
        yes_price=0.42, no_price=0.58, end_date_iso="",
    )
    assert m.implied_probability == 0.42


def test_market_context_passes_through_implied_probability() -> None:
    m = BinaryMarket(
        market_id="1", question="q", slug="s",
        yes_price=0.42, no_price=0.58, end_date_iso="",
    )
    ctx = MarketContext(market=m, intelligence=MarketIntelligence(market_id="1", query="q"))
    assert ctx.implied_probability == 0.42
