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

# KXBTC-<datehour>-B<bin_id>
# B-prefix range markets. Bin_id is typically the midpoint of the range
# (e.g. B86125 covers $86,000 to $86,249.99 with midpoint $86,125), but
# we don't parse the bin_id - the actual floor/cap come from the market
# record's `floor_strike` and `cap_strike` fields (more reliable than
# inferring from the ticker tail). Sprint 5 Day 7 added support.
_RANGE_RE = re.compile(
    r"^(?P<series>KXBTC)-(?P<datehour>\d+[A-Z]+\d+)-B(?P<bin>\d+(?:\.\d+)?)$"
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

    Unifies three series shapes:
      - KXBTC T-prefix: single threshold (strike from ticker, e.g.
        ``-T90749.99``). YES iff ``final_btc > strike_usd``.
        ``cap_strike_usd`` is None.
      - KXBTC15M: single threshold (strike from ``floor_strike`` on the
        market record). YES iff ``final_btc >= strike_usd``. Same shape
        as T-prefix from the loader's perspective.
      - KXBTC B-prefix: RANGE bin (Sprint 5 Day 7 addition). Both
        ``strike_usd`` (floor) AND ``cap_strike_usd`` are set. YES iff
        ``floor_strike <= final_btc < cap_strike``.

    Downstream code (backfill enumeration, loaders, strategy entry rules)
    should consume this type instead of branching on ticker shape.
    ``cap_strike_usd is None`` is the test for "this is a single-threshold
    market" vs "this is a range bin".
    """
    ticker: str
    series: str          # "KXBTC" or "KXBTC15M"
    strike_usd: float
    close_time_ms: int
    cap_strike_usd: float | None = None  # Set only for B-prefix range bins.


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
      - non-BTC series (KXSPX, KXETH, etc.)
      - KXBTC15M with no `floor_strike` or no parseable `close_time`
      - B-prefix without both `floor_strike` and `cap_strike`

    For KXBTC T-prefix: strike comes from the ticker. Close_time prefers
    the market record's `close_time` field when present (authoritative);
    falls back to synthesizing from the `datehour` token.

    For KXBTC15M: strike from `rec["floor_strike"]`, close_time from
    `rec["close_time"]`. Both are required — ticker-only parsing cannot
    produce these.

    For KXBTC B-prefix (Sprint 5 Day 7): floor_strike + cap_strike both
    required from the record. Returns a `KalshiBtcMarket` with
    `cap_strike_usd` set (the distinguishing field for range bins).
    Detected via the `strike_type == "between"` field on the record OR
    by ticker-shape fallback (B-prefix pattern) when strike_type is
    absent. Both paths cross-check that cap > floor.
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

    # KXBTC B-prefix range bin: ticker shape + both strikes on the record.
    # Detected either by `strike_type == "between"` OR by ticker pattern.
    if _RANGE_RE.match(ticker) is not None or rec.get("strike_type") == "between":
        if _RANGE_RE.match(ticker) is None:
            # strike_type says between, but ticker isn't B-prefix shape.
            # Conservative: reject - probably a different series.
            return None
        floor = rec.get("floor_strike")
        cap = rec.get("cap_strike")
        if not isinstance(floor, (int, float)) or floor <= 0:
            return None
        if not isinstance(cap, (int, float)) or cap <= 0:
            return None
        if cap <= floor:
            return None
        close_ms = _parse_iso_close_time_ms(rec.get("close_time"))
        if close_ms is None:
            return None
        return KalshiBtcMarket(
            ticker=ticker,
            series="KXBTC",
            strike_usd=float(floor),
            close_time_ms=close_ms,
            cap_strike_usd=float(cap),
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
