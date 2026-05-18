"""Orderbook reconstruction from Kalshi `orderbook_delta` streams.

Sprint 5 Step A produced ~1.8M orderbook_delta frames at
data/orderbook/date=*/market=*/part-*.parquet. Each frame is a price-
level delta on either the YES or NO side; reconstructing the full book
state at any timestamp requires replaying the delta sequence in order.

This module provides the primitive types and the reconstructor:

  - Orderbook: full book state (yes_side + no_side, each a price->qty map)
  - apply_delta_payload(book, payload): mutate book per one frame
  - iter_book_states(events): yield (ts_ms, book) snapshots over a stream

Kalshi orderbook semantics:

  - A "yes" side level at price P (cents) means: someone is bidding to BUY
    a YES share at P. The highest yes-side price is `yes_bid`.
  - A "no" side level at price P means: someone is bidding to BUY a NO
    share at P. The highest no-side price is `no_bid`.
  - Selling YES = buying NO. So `yes_ask = 100 - no_bid`.
  - Conversely `no_ask = 100 - yes_bid`.
  - Sane market: `yes_bid + no_bid <= 100`. The gap is the bid-ask
    spread (market makers' margin). When `yes_bid + no_bid > 100`,
    that's a crossed book = guaranteed arbitrage: buy both sides
    for total cost > 100 in mid math but receive $1.00 on settlement.

Delta payload schema (Kalshi prod, verified 2026-05-18 via probe):

  {
    "type": "orderbook_delta",
    "sid": 1,
    "seq": N,                        # top-level (not inside msg!)
    "msg": {
      "market_ticker": "...",
      "price_dollars": "0.4400",     # string, dollars
      "delta_fp": "-1100.56",        # string, signed qty delta in fp
      "side": "yes" | "no",
      "ts_ms": 1779129941827,
    }
  }

A negative `delta_fp` reduces qty at the price; if qty hits zero, the
level is removed (so `levels` stays small even after thousands of
deltas — each level's qty is the sum of all deltas that touched it).

Snapshot payload schema:

  {
    "type": "orderbook_snapshot",
    "seq": 1,
    "msg": {
      "market_ticker": "...",
      "yes_dollars_fp": [["0.0010", "1202.00"], ...],   # list of [price, qty]
      "no_dollars_fp": [["0.0010", "1202.00"], ...],    # (or "yes"/"no" only)
    }
  }

Tests: tests/test_orderbook.py.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any


def _price_to_cents(price_dollars: str | float) -> int | None:
    """Parse a Kalshi `price_dollars` string into integer cents.

    Examples:
        "0.4400" -> 44
        "0.0010" -> 0   (sub-cent prices clamp to nearest cent)
        "1.0000" -> 100
    """
    try:
        f = float(price_dollars)
    except (TypeError, ValueError):
        return None
    if f < 0 or f > 1.0001:  # tolerate floating-point edge
        return None
    return round(f * 100)


@dataclass(slots=True)
class OrderbookSide:
    """One side of a Kalshi orderbook: price (cents) -> qty (float).

    Mutated by `apply_delta`. Empty levels (qty <= 0) are removed so
    `best_price()` is meaningful and the levels dict stays small.
    """
    levels: dict[int, float] = field(default_factory=dict)

    def apply_delta(self, price_cents: int, delta_fp: float) -> None:
        new_qty = self.levels.get(price_cents, 0.0) + delta_fp
        if new_qty <= 1e-9:
            self.levels.pop(price_cents, None)
        else:
            self.levels[price_cents] = new_qty

    def best_price(self) -> int | None:
        """Highest price with positive qty.

        For a YES side, this is `yes_bid` (highest bid for YES shares).
        For a NO side, this is `no_bid` (highest bid for NO shares).
        """
        return max(self.levels) if self.levels else None

    def total_quantity(self) -> float:
        return sum(self.levels.values())

    def n_levels(self) -> int:
        return len(self.levels)


@dataclass(slots=True)
class Orderbook:
    """Full book state: YES side + NO side.

    Derived metrics:
      - yes_bid = best YES-side price (highest bidder for YES)
      - no_bid  = best NO-side price (highest bidder for NO)
      - yes_ask = 100 - no_bid  (sell-YES = buy-NO)
      - no_ask  = 100 - yes_bid (sell-NO = buy-YES)

    Crossed book signal: yes_bid + no_bid > 100 means both sides are
    paying premium → arbitrage opportunity.
    """
    yes_side: OrderbookSide = field(default_factory=OrderbookSide)
    no_side: OrderbookSide = field(default_factory=OrderbookSide)

    @property
    def yes_bid(self) -> int | None:
        return self.yes_side.best_price()

    @property
    def no_bid(self) -> int | None:
        return self.no_side.best_price()

    @property
    def yes_ask(self) -> int | None:
        nb = self.no_side.best_price()
        return None if nb is None else 100 - nb

    @property
    def no_ask(self) -> int | None:
        yb = self.yes_side.best_price()
        return None if yb is None else 100 - yb

    @property
    def yes_mid(self) -> float | None:
        """(yes_bid + yes_ask) / 2 if both present."""
        b, a = self.yes_bid, self.yes_ask
        if b is None or a is None:
            return None
        return (b + a) / 2.0

    @property
    def crossed_arb_cents(self) -> int | None:
        """yes_bid + no_bid - 100 when both sides present, else None.

        Positive value = crossed book = guaranteed arb opportunity of
        that many cents per (YES + NO) pair purchased.
        """
        yb, nb = self.yes_bid, self.no_bid
        if yb is None or nb is None:
            return None
        return yb + nb - 100

    def is_crossed(self) -> bool:
        ca = self.crossed_arb_cents
        return ca is not None and ca > 0

    def apply_snapshot(self, msg: dict[str, Any]) -> None:
        """Replace book state with a snapshot's price levels.

        Snapshot msg shape (Kalshi prod): {"yes_dollars_fp": [[price_str,
        qty_str], ...], "no_dollars_fp": [[price_str, qty_str], ...]}.
        Either key may be absent if the side is empty.
        """
        self.yes_side = OrderbookSide()
        self.no_side = OrderbookSide()
        for side_key, target in (
            ("yes_dollars_fp", self.yes_side),
            ("no_dollars_fp", self.no_side),
        ):
            levels = msg.get(side_key)
            if not isinstance(levels, list):
                continue
            for entry in levels:
                if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                    continue
                price = _price_to_cents(entry[0])
                if price is None:
                    continue
                try:
                    qty = float(entry[1])
                except (TypeError, ValueError):
                    continue
                if qty > 0:
                    target.levels[price] = qty

    def apply_delta_msg(self, msg: dict[str, Any]) -> bool:
        """Apply one `orderbook_delta` payload's `msg` block. Returns True
        if applied, False if the payload was malformed."""
        side = msg.get("side")
        if side not in ("yes", "no"):
            return False
        price = _price_to_cents(msg.get("price_dollars"))
        if price is None:
            return False
        try:
            delta = float(msg.get("delta_fp"))
        except (TypeError, ValueError):
            return False
        target = self.yes_side if side == "yes" else self.no_side
        target.apply_delta(price, delta)
        return True


# -------------------- streaming reconstructor --------------------


@dataclass(frozen=True, slots=True)
class BookSnapshotAt:
    """A point-in-time book sample with derived metrics pre-computed."""
    ts_ms: int
    sequence: int
    yes_bid: int | None
    no_bid: int | None
    yes_ask: int | None
    no_ask: int | None
    yes_levels: int
    no_levels: int
    crossed_arb_cents: int | None


def replay_events(
    events: Iterable[tuple[int, int, str, dict[str, Any]]],
) -> Iterator[BookSnapshotAt]:
    """Replay a stream of (ts_ms, sequence, frame_type, payload) tuples.

    Yields one `BookSnapshotAt` per event after applying it. Snapshot
    events reset the book; delta events mutate it incrementally.
    """
    book = Orderbook()
    for ts_ms, seq, frame_type, payload in events:
        msg = payload.get("msg") if isinstance(payload, dict) else None
        if not isinstance(msg, dict):
            continue
        if frame_type == "orderbook_snapshot":
            book.apply_snapshot(msg)
        elif frame_type == "orderbook_delta":
            ok = book.apply_delta_msg(msg)
            if not ok:
                continue
        else:
            continue
        yield BookSnapshotAt(
            ts_ms=ts_ms,
            sequence=seq,
            yes_bid=book.yes_bid,
            no_bid=book.no_bid,
            yes_ask=book.yes_ask,
            no_ask=book.no_ask,
            yes_levels=book.yes_side.n_levels(),
            no_levels=book.no_side.n_levels(),
            crossed_arb_cents=book.crossed_arb_cents,
        )
