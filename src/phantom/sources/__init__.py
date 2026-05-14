"""Concrete external price source implementations.

This package is SEPARATE from `phantom.signals` because the concrete
implementations need `asyncio`, `websockets`, and `time` — which are
forbidden in `signals/` and `strategy/` by the contract test. The
abstractions (`ExternalPriceSource` Protocol, `ExternalSample`,
`SourceHealth`) live in `signals/`; this package implements them.

The runner (live or backtest) imports from `sources/`. Strategies never
do — they only see the Protocol.
"""
from phantom.sources.binance import (
    BinanceTickerStream,
    parse_binance_bookticker,
)
from phantom.sources.coinbase import (
    CoinbaseTickerStream,
    parse_coinbase_ticker,
)

__all__ = [
    "BinanceTickerStream",
    "CoinbaseTickerStream",
    "parse_binance_bookticker",
    "parse_coinbase_ticker",
]
