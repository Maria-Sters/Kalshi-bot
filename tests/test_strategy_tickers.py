from __future__ import annotations

import pytest

from phantom.strategy.tickers import (
    BtcThresholdTicker,
    KalshiBtcMarket,
    from_market_record,
    parse_btc_threshold,
)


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


# -----------------------------------------------------------------------------
# Sprint 4 Day 8 pivot: KXBTC15M support via from_market_record
# -----------------------------------------------------------------------------


def test_parse_threshold_rejects_kxbtc15m() -> None:
    """KXBTC15M tickers don't encode the strike — must go through from_market_record."""
    assert parse_btc_threshold("KXBTC15M-26MAY160830-30") is None


def test_from_market_record_t_prefix_uses_ticker_strike() -> None:
    rec = {
        "ticker": "KXBTC-26MAY1417-T90749.99",
        "close_time": "2026-05-14T17:00:00Z",
    }
    m = from_market_record(rec)
    assert m is not None
    assert isinstance(m, KalshiBtcMarket)
    assert m.series == "KXBTC"
    assert m.ticker == "KXBTC-26MAY1417-T90749.99"
    assert m.strike_usd == 90749.99
    # 2026-05-14T17:00:00Z in epoch ms.
    assert m.close_time_ms == 1778778000000


def test_from_market_record_t_prefix_falls_back_to_datehour() -> None:
    """When close_time is absent, the T-prefix datehour token still resolves."""
    rec = {"ticker": "KXBTC-26MAY1417-T90749.99"}  # no close_time
    m = from_market_record(rec)
    assert m is not None
    assert m.series == "KXBTC"
    assert m.strike_usd == 90749.99
    # 26MAY1417 -> 2026-05-14T17:00:00Z
    assert m.close_time_ms == 1778778000000


def test_from_market_record_t_prefix_close_time_takes_priority() -> None:
    """Server-provided close_time wins over ticker-derived synthesis."""
    rec = {
        "ticker": "KXBTC-26MAY1417-T90749.99",
        "close_time": "2026-05-14T17:15:00Z",  # 15 min after datehour
    }
    m = from_market_record(rec)
    assert m is not None
    # 2026-05-14T17:15:00Z = 1778778900000 ms (not 1778778000000)
    assert m.close_time_ms == 1778778900000


def test_from_market_record_kxbtc15m_reads_floor_strike() -> None:
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 78039.08,
        "close_time": "2026-05-16T12:30:00Z",
        "strike_type": "greater_or_equal",
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.series == "KXBTC15M"
    assert m.ticker == "KXBTC15M-26MAY160830-30"
    assert m.strike_usd == 78039.08
    assert m.close_time_ms == 1778934600000


def test_from_market_record_kxbtc15m_accepts_integer_strike() -> None:
    """floor_strike may serialize as int when it's a whole-dollar value."""
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 78000,
        "close_time": "2026-05-16T12:30:00Z",
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.strike_usd == 78000.0


def test_from_market_record_kxbtc15m_missing_floor_strike_returns_none() -> None:
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "close_time": "2026-05-16T12:30:00Z",
        # no floor_strike
    }
    assert from_market_record(rec) is None


def test_from_market_record_kxbtc15m_null_floor_strike_returns_none() -> None:
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": None,
        "close_time": "2026-05-16T12:30:00Z",
    }
    assert from_market_record(rec) is None


def test_from_market_record_kxbtc15m_zero_floor_strike_returns_none() -> None:
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 0,
        "close_time": "2026-05-16T12:30:00Z",
    }
    assert from_market_record(rec) is None


def test_from_market_record_kxbtc15m_missing_close_time_returns_none() -> None:
    """KXBTC15M needs the server close_time — no fallback path."""
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 78039.08,
    }
    assert from_market_record(rec) is None


def test_from_market_record_b_prefix_missing_strikes_returns_none() -> None:
    """B-prefix record without floor_strike + cap_strike is rejected."""
    rec = {
        "ticker": "KXBTC-26MAY1417-B90625",
        "close_time": "2026-05-14T17:00:00Z",
    }
    assert from_market_record(rec) is None


def test_from_market_record_b_prefix_happy_path() -> None:
    """Sprint 5 Day 7: B-prefix range bin with both strikes parses."""
    rec = {
        "ticker": "KXBTC-26MAY1917-B86125",
        "close_time": "2026-05-19T21:00:00Z",
        "floor_strike": 86000.0,
        "cap_strike": 86249.99,
        "strike_type": "between",
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.ticker == "KXBTC-26MAY1917-B86125"
    assert m.series == "KXBTC"
    assert m.strike_usd == 86000.0
    assert m.cap_strike_usd == 86249.99


def test_from_market_record_b_prefix_works_without_strike_type_field() -> None:
    """Ticker-shape alone (B-prefix pattern) is enough to detect range bins.

    Some discovery responses may omit `strike_type`; the parser falls
    back to the ticker pattern when both strikes are present.
    """
    rec = {
        "ticker": "KXBTC-26MAY1917-B86125",
        "close_time": "2026-05-19T21:00:00Z",
        "floor_strike": 86000.0,
        "cap_strike": 86249.99,
        # No strike_type key
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.cap_strike_usd == 86249.99


def test_from_market_record_b_prefix_cap_below_floor_returns_none() -> None:
    """Defensive: a malformed range where cap <= floor is rejected."""
    rec = {
        "ticker": "KXBTC-26MAY1917-B86125",
        "close_time": "2026-05-19T21:00:00Z",
        "floor_strike": 86000.0,
        "cap_strike": 85000.0,  # below floor
        "strike_type": "between",
    }
    assert from_market_record(rec) is None


def test_from_market_record_b_prefix_zero_strikes_returns_none() -> None:
    """A B-prefix record with 0 strikes is malformed."""
    rec = {
        "ticker": "KXBTC-26MAY1917-B86125",
        "close_time": "2026-05-19T21:00:00Z",
        "floor_strike": 0.0,
        "cap_strike": 86249.99,
        "strike_type": "between",
    }
    assert from_market_record(rec) is None


def test_from_market_record_t_prefix_does_not_set_cap_strike() -> None:
    """Single-threshold markets must have cap_strike_usd = None."""
    rec = {
        "ticker": "KXBTC-26MAY1417-T90749.99",
        "close_time": "2026-05-14T17:00:00Z",
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.cap_strike_usd is None


def test_from_market_record_kxbtc15m_does_not_set_cap_strike() -> None:
    """KXBTC15M is a single-threshold series; cap_strike_usd = None."""
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "close_time": "2026-05-16T08:30:00Z",
        "floor_strike": 78039.08,
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.cap_strike_usd is None


def test_from_market_record_strike_type_between_non_b_prefix_returns_none() -> None:
    """Defensive: strike_type='between' on a non-B-prefix ticker is rejected."""
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "close_time": "2026-05-16T08:30:00Z",
        "floor_strike": 78039.08,
        "cap_strike": 78289.99,
        "strike_type": "between",
    }
    # Should still resolve as KXBTC15M (the B-prefix detector requires
    # ticker pattern match), but won't be treated as a range bin.
    m = from_market_record(rec)
    # Either: rejected outright (conservative), OR treated as KXBTC15M
    # without cap. We choose conservative-reject to flag schema confusion.
    assert m is None


def test_from_market_record_non_btc_series_returns_none() -> None:
    rec = {
        "ticker": "KXSPX-26MAY1417-T5000",
        "close_time": "2026-05-14T17:00:00Z",
    }
    assert from_market_record(rec) is None


def test_from_market_record_handles_malformed_inputs() -> None:
    assert from_market_record(None) is None  # type: ignore[arg-type]
    assert from_market_record("not a dict") is None  # type: ignore[arg-type]
    assert from_market_record({}) is None
    assert from_market_record({"ticker": ""}) is None
    assert from_market_record({"ticker": 12345}) is None


def test_from_market_record_handles_unparseable_close_time() -> None:
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 78039.08,
        "close_time": "not-an-iso-string",
    }
    assert from_market_record(rec) is None


def test_from_market_record_handles_z_suffix_close_time() -> None:
    """Kalshi emits close_time with trailing 'Z' rather than '+00:00'."""
    rec = {
        "ticker": "KXBTC15M-26MAY160830-30",
        "floor_strike": 78039.08,
        "close_time": "2026-05-16T12:30:00Z",
    }
    m = from_market_record(rec)
    assert m is not None
    assert m.close_time_ms == 1778934600000


def test_kalshi_btc_market_is_frozen() -> None:
    m = KalshiBtcMarket(
        ticker="KXBTC15M-26MAY160830-30",
        series="KXBTC15M",
        strike_usd=78039.08,
        close_time_ms=1778934600000,
    )
    with pytest.raises((AttributeError, Exception)):
        m.strike_usd = 99.0  # type: ignore[misc]
