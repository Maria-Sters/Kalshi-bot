"""Kalshi BTC ticker parsing.

Two BTC series are supported as of Sprint 4 Day 8 pivot:

  - **KXBTC** (1-hour resolution, T-prefix threshold encoding):
        KXBTC-{DATEHOUR}-T{PRICE}
        e.g. KXBTC-26MAY1417-T90749.99
        Strike and close-time are encoded *in the ticker*. The B-prefix
        variant (range markets) is not currently supported.

  - **KXBTC15M** (15-minute resolution, market-record encoded):
        KXBTC15M-{YYMMM}{DDHHMM}-{BIN}
        e.g. KXBTC15M-26MAY160830-30
        The tail (`-30`) is an opaque event-bin code, NOT the strike.
        Strike lives in `floor_strike` on the market record;
        close-time lives in `close_time`.

`parse_btc_threshold` answers "can I parse the strike from this ticker
string alone?" and is therefore KXBTC-T-only by design. The higher-level
`from_market_record` handles both series by combining ticker + market
record data into a uniform `KalshiBtcMarket` shape.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# KXBTC-<datehour>-T<price>
# Price is a decimal number (may include .99 suffix).
_THRESHOLD_RE = re.compile(
    r"^(?P<series>KXBTC)-(?P<datehour>\d+[A-Z]+\d+)-T(?P<price>\d+(?:\.\d+)?)$"
)

# KXBTC15M-<datetimecode>-<bin>
# The datetimecode is YYMMMDDHHMM (e.g. 26MAY160830 = 2026-May-16 08:30).
# The bin tail is a free-form alphanumeric event identifier.
_KXBTC15M_RE = re.compile(
    r"^KXBTC15M-(?P<datetime>\d+[A-Z]+\d+)-(?P<bin>[A-Za-z0-9.\-]+)$"
)


@dataclass(frozen=True, slots=True)
class BtcThresholdTicker:
    """A parsed KXBTC threshold ticker."""
    series: str
    datehour: str        # e.g. "26MAY1417"
    threshold_usd: float


@dataclass(frozen=True, slots=True)
class KalshiBtcMarket:
    """A BTC market with strike + close-time resolved from ticker AND record.

    Unifies KXBTC (T-prefix, strike-in-ticker) and KXBTC15M (strike-from-
    market-record). Downstream code (backfill enumeration, loaders,
    strategy entry rules) should consume this type instead of branching
    on ticker shape.
    """
    ticker: str
    series: str          # "KXBTC" or "KXBTC15M"
    strike_usd: float
    close_time_ms: int


def parse_btc_threshold(ticker: str) -> BtcThresholdTicker | None:
    """Parse a KXBTC threshold ticker. Returns None if not a T-prefix BTC ticker.

    Examples:
        >>> parse_btc_threshold("KXBTC-26MAY1417-T90749.99")
        BtcThresholdTicker(series='KXBTC', datehour='26MAY1417', threshold_usd=90749.99)

        >>> parse_btc_threshold("KXBTC-26MAY1417-B90625")     # B-prefix -> None
        >>> parse_btc_threshold("KXSPX-...")                  # not BTC -> None
        >>> parse_btc_threshold("KXBTC15M-26MAY160830-30")    # 15-min series -> None
    """
    if not isinstance(ticker, str):
        return None
    m = _THRESHOLD_RE.match(ticker)
    if m is None:
        return None
    try:
        threshold = float(m.group("price"))
    except (TypeError, ValueError):
        return None
    if threshold <= 0:
        return None
    return BtcThresholdTicker(
        series=m.group("series"),
        datehour=m.group("datehour"),
        threshold_usd=threshold,
    )


def _parse_iso_close_time_ms(value: Any) -> int | None:
    """Parse an ISO-8601 close_time into epoch ms; None if unparseable."""
    if not isinstance(value, str) or not value:
        return None
    s = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _datehour_to_close_time_ms(datehour: str) -> int | None:
    """Convert a KXBTC `datehour` token (e.g. '26MAY1417') to epoch ms."""
    if not datehour:
        return None
    try:
        dt = datetime.strptime(datehour, "%y%b%d%H").replace(tzinfo=UTC)
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def from_market_record(rec: Any) -> KalshiBtcMarket | None:
    """Build a `KalshiBtcMarket` from a Kalshi `/markets` response item.

    Returns None when the record is not a recognized BTC market shape:
      - missing/non-string ticker
      - B-prefix KXBTC (range markets — not currently strategy-supported)
      - non-BTC series (KXSPX, KXETH, etc.)
      - KXBTC15M with no `floor_strike` or no parseable `close_time`

    For KXBTC T-prefix: strike comes from the ticker. Close_time prefers
    the market record's `close_time` field when present (authoritative);
    falls back to synthesizing from the `datehour` token.

    For KXBTC15M: strike from `rec["floor_strike"]`, close_time from
    `rec["close_time"]`. Both are required — ticker-only parsing cannot
    produce these.
    """
    if not isinstance(rec, dict):
        return None
    ticker = rec.get("ticker")
    if not isinstance(ticker, str) or not ticker:
        return None

    parsed = parse_btc_threshold(ticker)
    if parsed is not None:
        close_ms = _parse_iso_close_time_ms(rec.get("close_time"))
        if close_ms is None:
            close_ms = _datehour_to_close_time_ms(parsed.datehour)
        if close_ms is None:
            return None
        return KalshiBtcMarket(
            ticker=ticker,
            series=parsed.series,
            strike_usd=parsed.threshold_usd,
            close_time_ms=close_ms,
        )

    if _KXBTC15M_RE.match(ticker) is not None:
        strike = rec.get("floor_strike")
        if not isinstance(strike, (int, float)) or strike <= 0:
            return None
        close_ms = _parse_iso_close_time_ms(rec.get("close_time"))
        if close_ms is None:
            return None
        return KalshiBtcMarket(
            ticker=ticker,
            series="KXBTC15M",
            strike_usd=float(strike),
            close_time_ms=close_ms,
        )

    return None
