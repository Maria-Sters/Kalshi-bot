"""Strategy event types.

The runner (live or backtest) emits one of these events; the strategy's
`on_event` returns a tuple of `Action`s. Events are immutable.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class WindowOpen:
    """Fired once when a trading window opens for a market.

    For Type 1 strategies this is typically the only event that matters —
    they decide entry here and let the runner handle exits via filled
    limit ladders. For Type 2 (market making) the strategy responds to
    every Tick.
    """
    market_ticker: str
    window_open_at: float       # logical seconds
    window_close_at: float


@dataclass(frozen=True, slots=True)
class Tick:
    """A new accepted tick post-dedup. The strategy sees the live mid here."""
    market_ticker: str
    ts: float                   # logical seconds
    sequence: int
    yes_bid_cents: int | None
    yes_ask_cents: int | None


@dataclass(frozen=True, slots=True)
class Fill:
    """One of the strategy's open orders just filled.

    The runner converts Kalshi's fill notification into this event. Note
    that `count` is the *just-filled* count, not the total — for partial
    fills, multiple Fill events may arrive for one order.

    `action` distinguishes a buy fill (entering position) from a sell fill
    (exiting via a placed limit). Defaults to "buy" so Sprint 2 test
    fixtures that don't specify the field continue to mean "entry fill."
    Sprint 3 Day 7 introduced the field so multi-leg strategies can ignore
    sell fills (the runner handles exit-side accounting).
    """
    order_id: str
    client_order_id: str
    market_ticker: str
    side: Literal["yes", "no"]
    price_cents: int
    count: int
    ts: float
    action: Literal["buy", "sell"] = "buy"


@dataclass(frozen=True, slots=True)
class OrderRejected:
    """An order the strategy submitted was rejected by the exchange.

    Reason is preserved as Kalshi's error code (e.g. "insufficient_balance",
    "exchange_is_paused"). Strategy logic can branch on this — e.g. retry
    with smaller size, or skip the window.
    """
    client_order_id: str
    market_ticker: str
    reason: str
    raw_message: str
    ts: float


@dataclass(frozen=True, slots=True)
class WindowClose:
    """The market resolved or close_time passed. Final event for this window."""
    market_ticker: str
    closed_at: float
    resolution: Literal["yes", "no", "unresolved"] = "unresolved"


# Union type alias for the event dispatch.
Event = WindowOpen | Tick | Fill | OrderRejected | WindowClose
