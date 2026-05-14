from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class RejectionReason(StrEnum):
    FIRST_TICK = "first_tick"          # L4: cached snapshot, dropped on purpose
    STALE = "stale"                    # L3: >15c delta from warmup baseline
    DUPLICATE = "duplicate"            # L2: another connection got there first
    JITTER_CULL = "jitter_cull"        # L6: connection's frame dropped because it was culled
    NON_DATA = "non_data"              # subscribe-ack, ping, error frame — not a tick
    WARMUP_FAIL = "warmup_fail"        # L1: window-wide skip


@dataclass(frozen=True, slots=True)
class Frame:
    """A WebSocket frame as received from a single connection, post-JSON-parse.

    `payload` is the raw dict from Kalshi. Convenience accessors below return
    typed values when the frame is a tick; otherwise None.

    Note: `frozen=True` prevents reassignment of the `payload` field, but
    the dict's contents are still mutable. Callers must not mutate
    `payload` after frame construction.
    """
    conn_id: str
    received_at: float  # monotonic seconds
    payload: dict[str, Any]

    @property
    def frame_type(self) -> str:
        return str(self.payload.get("type", ""))

    @property
    def is_tick(self) -> bool:
        return self.frame_type in {"orderbook_delta", "orderbook_snapshot", "ticker_v2", "trade"}

    @property
    def market_ticker(self) -> str | None:
        msg = self.payload.get("msg") or {}
        ticker = msg.get("market_ticker") or msg.get("ticker")
        return str(ticker) if ticker else None

    @property
    def sequence(self) -> int | None:
        msg = self.payload.get("msg") or {}
        seq = msg.get("seq")
        return int(seq) if seq is not None else None

    @property
    def mid_price_cents(self) -> int | None:
        """Best-effort midpoint from a frame, in integer cents.

        Floor-divides `(bid + ask) // 2`, so an odd-cents book like
        `bid=49, ask=50` returns 49, not 49.5. For a 1c-tick book this is
        adequate; Sprint 2's local book model will use a higher-resolution
        midpoint when needed.

        For orderbook frames Kalshi may emit `yes_bid`/`yes_ask` or deltas;
        this returns None when shape is unfamiliar or either side is
        missing/non-numeric.
        """
        msg = self.payload.get("msg") or {}
        bid = msg.get("yes_bid")
        ask = msg.get("yes_ask")
        if bid is None or ask is None:
            return None
        try:
            return (int(bid) + int(ask)) // 2
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class AcceptedTick:
    """A tick frame that passed all enabled filters."""
    conn_id: str
    received_at: float
    market_ticker: str
    sequence: int
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Rejected:
    """A frame that was filtered out, kept as a counter."""
    conn_id: str
    received_at: float
    reason: RejectionReason
    detail: str = ""
