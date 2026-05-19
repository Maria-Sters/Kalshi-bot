"""MarketView — the only thing a strategy sees.

Frozen dataclasses, no methods that hit the network. The runner builds a
fresh view per event and passes it into `Strategy.on_event`. This is the
contract that makes backtest == live: a strategy literally cannot reach
past the view to ask for real time or a fresh orderbook.

`view.now` is **logical** time (seconds). In live, this is monotonic time
from the pool's clock; in backtest, this is the row timestamp from the
DuckDB replay. The strategy treats it the same either way.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class TickSummary:
    """A compact view of a single Kalshi tick."""
    ts: float
    yes_bid_cents: int | None
    yes_ask_cents: int | None

    @property
    def mid_cents(self) -> int | None:
        if self.yes_bid_cents is None or self.yes_ask_cents is None:
            return None
        return (self.yes_bid_cents + self.yes_ask_cents) // 2


@dataclass(frozen=True, slots=True)
class ExternalSnapshot:
    """Latest state of the external price feed (Binance / Coinbase consensus).

    `price` is USD; the strategy's own market is in cents — strategies do
    the conversion themselves (typically: "is BTC > my market's threshold?").

    `disagreement_bps` is the absolute basis-point spread between
    constituent sources when this comes from a `ConsensusExternalSource`.
    0 when a single source feeds it directly. `healthy` flips to False
    when staleness or disagreement exceeds the source's thresholds.
    """
    price: float
    ts: float                           # logical seconds
    recent_prices: tuple[float, ...]    # oldest first; bounded by source
    disagreement_bps: int = 0
    healthy: bool = True


@dataclass(frozen=True, slots=True)
class PositionView:
    """The strategy's own open position. Read-only view; runner reconstructs from fills."""
    side: Literal["yes", "no"]
    entry_price_cents: int
    count: int                          # net open contracts (filled minus closed)
    entered_at: float
    target_exit_cents: int | None       # populated by strategy at entry time
    open_orders_count: int = 0          # number of outstanding orders (exits, etc.)


@dataclass(frozen=True, slots=True)
class MarketView:
    """The complete state visible to a strategy at one event time.

    Built afresh by the runner per `Strategy.on_event` call. The strategy
    must treat this as the entire universe — no reaching past it.

    `strike_usd` (Sprint 4 Day 8) is the per-market strike threshold in
    USD. Populated by the loader/runner from authoritative source
    (Kalshi `floor_strike` on the market record, or ticker-string
    parsing for KXBTC T-prefix). When None, strategies should fall back
    to whatever ticker-parsing mechanism they have — KXBTC T-prefix can
    self-recover via `parse_btc_threshold(market_ticker)`; KXBTC15M
    cannot and depends on this field being populated.

    `cap_strike_usd` (Sprint 5 Day 8) marks B-prefix range bins: when
    present, the market resolves YES iff `strike_usd <= S_T < cap_strike_usd`
    (floor-inclusive, cap-exclusive — Kalshi's range-bin predicate).
    When None, the market is a single-threshold T-prefix / KXBTC15M
    style market and the strategy should treat `strike_usd` as a
    one-sided threshold.
    """
    market_ticker: str
    yes_bid_cents: int | None
    yes_ask_cents: int | None
    window_open_at: float
    window_close_at: float
    now: float                          # logical seconds
    recent_kalshi_ticks: tuple[TickSummary, ...]
    external: ExternalSnapshot
    position: PositionView | None       # None if no open position
    strike_usd: float | None = None
    cap_strike_usd: float | None = None

    @property
    def mid_cents(self) -> int | None:
        if self.yes_bid_cents is None or self.yes_ask_cents is None:
            return None
        return (self.yes_bid_cents + self.yes_ask_cents) // 2

    @property
    def spread_cents(self) -> int | None:
        if self.yes_bid_cents is None or self.yes_ask_cents is None:
            return None
        return self.yes_ask_cents - self.yes_bid_cents

    @property
    def seconds_to_close(self) -> float:
        return max(0.0, self.window_close_at - self.now)

    @property
    def has_open_position(self) -> bool:
        return self.position is not None and self.position.count > 0
