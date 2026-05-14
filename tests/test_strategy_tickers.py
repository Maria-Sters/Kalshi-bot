from __future__ import annotations

import pytest

from phantom.strategy.tickers import BtcThresholdTicker, parse_btc_threshold


def test_parse_threshold_with_decimal() -> None:
    t = parse_btc_threshold("KXBTC-26MAY1417-T90749.99")
    assert t is not None
    assert t.series == "KXBTC"
    assert t.datehour == "26MAY1417"
    assert t.threshold_usd == 90749.99


def test_parse_threshold_integer_price() -> None:
    t = parse_btc_threshold("KXBTC-26MAY1600-T88799")
    assert t is not None
    assert t.threshold_usd == 88799.0


def test_parse_threshold_returns_btc_threshold_ticker_dataclass() -> None:
    t = parse_btc_threshold("KXBTC-26MAY1417-T90749.99")
    assert isinstance(t, BtcThresholdTicker)


def test_parse_threshold_between_prefix_returns_none() -> None:
    """B-prefix tickers are not yet supported (range markets)."""
    assert parse_btc_threshold("KXBTC-26MAY1417-B90625") is None


def test_parse_threshold_non_btc_returns_none() -> None:
    assert parse_btc_threshold("KXSPX-26MAY1417-T5000") is None
    assert parse_btc_threshold("KXETH-26MAY1417-T3000") is None


def test_parse_threshold_malformed_returns_none() -> None:
    assert parse_btc_threshold("not-a-ticker") is None
    assert parse_btc_threshold("KXBTC-noT-here") is None
    assert parse_btc_threshold("") is None


def test_parse_threshold_zero_or_negative_price_returns_none() -> None:
    """A threshold of 0 USD is meaningless; reject."""
    assert parse_btc_threshold("KXBTC-26MAY1417-T0") is None
    assert parse_btc_threshold("KXBTC-26MAY1417-T0.00") is None


def test_parse_threshold_non_string_returns_none() -> None:
    assert parse_btc_threshold(None) is None  # type: ignore[arg-type]
    assert parse_btc_threshold(12345) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("ticker,expected_price", [
    ("KXBTC-26JAN0117-T50000", 50000.0),
    ("KXBTC-26JAN0117-T50000.5", 50000.5),
    ("KXBTC-26DEC3123-T200000.99", 200000.99),
    ("KXBTC-26FEB0112-T1.0", 1.0),
])
def test_parse_threshold_parametrized(ticker: str, expected_price: float) -> None:
    t = parse_btc_threshold(ticker)
    assert t is not None
    assert t.threshold_usd == expected_price


def test_btc_threshold_ticker_is_frozen() -> None:
    t = BtcThresholdTicker(series="KXBTC", datehour="X", threshold_usd=1.0)
    with pytest.raises((AttributeError, Exception)):
        t.threshold_usd = 2.0  # type: ignore[misc]
