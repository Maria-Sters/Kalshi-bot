"""Limit-order fill simulation for backtest replay.

A `FillSimulator` accepts `EnterLimit` actions from a strategy and
emits `SimulatedFill` events when subsequent ticks cross the limit
price. Stateful — tracks open orders by simulated `order_id`.

Fill rules (single-tick, no partial fills in Sprint 2):
  - BUY YES at X cents fills when yes_ask <= X
  - BUY NO  at X cents fills when (100 - yes_bid) <= X
  - SELL YES at X cents fills when yes_bid >= X
  - SELL NO  at X cents fills when (100 - yes_ask) >= X

Partial fills, market impact, queue position — all deferred. For a
window-open strategy with small size, this is realistic.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from phantom.strategy.actions import EnterLimit


@dataclass(frozen=True, slots=True)
class SimulatedFill:
    """One fill emitted by the simulator."""
    order_id: str
    client_order_id: str
    market_ticker: str
    side: Literal["yes", "no"]
    action: Literal["buy", "sell"]
    price_cents: int
    count: int
    ts: float


def _order_fills(
    order: EnterLimit,
    yes_bid_cents: int | None,
    yes_ask_cents: int | None,
) -> bool:
    """Pure predicate: would this limit order fill against (bid, ask)?"""
    if order.action == "buy" and order.side == "yes":
        return yes_ask_cents is not None and yes_ask_cents <= order.price_cents
    if order.action == "buy" and order.side == "no":
        if yes_bid_cents is None:
            return False
        return (100 - yes_bid_cents) <= order.price_cents
    if order.action == "sell" and order.side == "yes":
        return yes_bid_cents is not None and yes_bid_cents >= order.price_cents
    if order.action == "sell" and order.side == "no":
        if yes_ask_cents is None:
            return False
        return (100 - yes_ask_cents) >= order.price_cents
    return False


class FillSimulator:
    """Tracks open EnterLimit orders, emits SimulatedFills on tick crossings.

    Simulator state is per-window — construct fresh per `BacktestWindow`.
    """

    def __init__(self) -> None:
        self._open: dict[str, EnterLimit] = {}
        self._next_id = 0

    @property
    def open_orders(self) -> dict[str, EnterLimit]:
        """Read-only view of currently open orders by simulated order_id."""
        return dict(self._open)

    def submit(self, order: EnterLimit) -> str:
        """Accept an EnterLimit; return the simulated order_id."""
        oid = f"sim-{self._next_id:06d}"
        self._next_id += 1
        self._open[oid] = order
        return oid

    def cancel(self, order_id: str) -> bool:
        """Cancel an open order. Returns True if it existed; False otherwise."""
        return self._open.pop(order_id, None) is not None

    def step(
        self,
        *,
        ts: float,
        yes_bid_cents: int | None,
        yes_ask_cents: int | None,
    ) -> list[SimulatedFill]:
        """Advance one tick. Returns any fills that occur, in insertion order.

        Orders that fill are removed from open_orders. Multiple orders may
        fill against the same tick (e.g. both an entry and an exit).
        """
        fills: list[SimulatedFill] = []
        for oid, order in list(self._open.items()):
            if _order_fills(order, yes_bid_cents, yes_ask_cents):
                fills.append(SimulatedFill(
                    order_id=oid,
                    client_order_id=order.client_order_id,
                    market_ticker=order.market_ticker,
                    side=order.side,
                    action=order.action,
                    price_cents=order.price_cents,
                    count=order.count,
                    ts=ts,
                ))
                del self._open[oid]
        return fills
