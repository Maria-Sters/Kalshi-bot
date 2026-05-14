"""Kalshi BTC ticker parsing.

KXBTC tickers encode three things in a fixed format:
    KXBTC-{DATEHOUR}-{KIND}{PRICE}

Examples observed on demo:
    KXBTC-26MAY1417-T90749.99     # threshold: YES if BTC > 90749.99 at close
    KXBTC-26MAY1417-B90625        # between: YES if BTC lands in a range around 90625
    KXBTC-26MAY1600-T88799.99     # different close window

This module only parses the T-prefix (threshold) tickers — Type 1
strategies bet on directional moves vs a single threshold. B-prefix
"between" tickers need range modeling and live with a future strategy.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# KXBTC-<datehour>-T<price>
# Price is a decimal number (may include .99 suffix).
_THRESHOLD_RE = re.compile(
    r"^(?P<series>KXBTC)-(?P<datehour>\d+[A-Z]+\d+)-T(?P<price>\d+(?:\.\d+)?)$"
)


@dataclass(frozen=True, slots=True)
class BtcThresholdTicker:
    """A parsed KXBTC threshold ticker."""
    series: str
    datehour: str        # e.g. "26MAY1417"
    threshold_usd: float


def parse_btc_threshold(ticker: str) -> BtcThresholdTicker | None:
    """Parse a KXBTC threshold ticker. Returns None if not a T-prefix BTC ticker.

    Examples:
        >>> parse_btc_threshold("KXBTC-26MAY1417-T90749.99")
        BtcThresholdTicker(series='KXBTC', datehour='26MAY1417', threshold_usd=90749.99)

        >>> parse_btc_threshold("KXBTC-26MAY1417-B90625")     # B-prefix -> None
        >>> parse_btc_threshold("KXSPX-...")                  # not BTC -> None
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
