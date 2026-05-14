"""Strategy action types.

The strategy returns a tuple of these from `on_event`. The runner
translates each into the appropriate Kalshi API call (live) or simulated
fill (backtest). The strategy never touches the API directly.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class EnterLimit:
    """Place a limit order at a specific price.

    `client_order_id` must be set by the strategy so the runner can
    correlate the resulting `Fill` event back to this action. The same
    cid replayed in backtest produces deterministic correlation.

    `action` selects entry ("buy") or exit ("sell"). Opening a position
    is `action="buy"`; scaling out of a position uses `action="sell"`
    on the same `side` (Kalshi's CLOB accepts limit-sell orders that
    close existing contracts at the limit price).
    """
    market_ticker: str
    side: Literal["yes", "no"]
    price_cents: int
    count: int
    client_order_id: str
    action: Literal["buy", "sell"] = "buy"


@dataclass(frozen=True, slots=True)
class CancelOrder:
    """Cancel an outstanding limit order by its broker order_id.

    The runner is responsible for tracking the mapping client_order_id
    -> order_id (via the place_order response); the strategy refers to
    the broker order_id once known.
    """
    order_id: str


@dataclass(frozen=True, slots=True)
class ReplaceOrder:
    """Atomically cancel and replace an outstanding order.

    Saves one round-trip vs separate cancel + enter. Kalshi supports
    this; backtest simulates atomic replacement.
    """
    order_id: str
    new_price_cents: int
    new_count: int


@dataclass(frozen=True, slots=True)
class NoOp:
    """Explicit do-nothing.

    Useful when a strategy wants to record a decision (with `reason`) but
    not actually place an order. Backtest harness keeps these for log
    analysis; live runner records the reason and moves on.
    """
    reason: str = ""


Action = EnterLimit | CancelOrder | ReplaceOrder | NoOp
