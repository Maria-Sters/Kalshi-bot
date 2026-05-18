from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


def _now_ms() -> int:
    """Current wall-clock time as epoch milliseconds.

    Module-level so the default_factory below is picklable and so tests
    can monkey-patch this single hook if they need deterministic
    timestamps. The capture happens at object construction, not at
    annotation evaluation.
    """
    return int(time.time() * 1000)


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

    `received_at` is monotonic seconds (for in-process latency math);
    `received_at_ms` is epoch milliseconds wall-clock (for cross-process
    correlation, recording, and matching against external timestamps).
    Both are captured at frame construction by default; the monotonic
    one explicitly via the conn's injected clock, the wall-clock one
    via `_now_ms()` if the caller didn't specify it. Sprint 1 backlog
    item: closes the "received_at_ms on AcceptedTick" deferred ask.
    """
    conn_id: str
    received_at: float  # monotonic seconds
    payload: dict[str, Any]
    received_at_ms: int = field(default_factory=_now_ms)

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
        """Per-channel sequence number for the L2 dedupe gate.

        Kalshi's WS schema puts `seq` at the TOP level of the payload,
        not nested in `msg` (verified by direct probe 2026-05-18 against
        api.elections.kalshi.com — orderbook_snapshot and orderbook_delta
        frames both carry seq at the top alongside `type`, `sid`).

        Sprint 1 fixtures and the demo schema appear to have nested
        seq inside msg, which is why the parser was originally written
        to look there. The prod schema does not match. We check both
        locations to be safe across schema rotations — top level first
        because that's what prod returns.
        """
        seq = self.payload.get("seq")
        if seq is None:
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
    """A tick frame that passed all enabled filters.

    `received_at_ms` is epoch milliseconds wall-clock, propagated from
    the originating Frame so the timestamp doesn't drift between frame
    construction and accept-classification. Downstream consumers
    (ParquetRecorder, PoolStrategyAdapter) use this for wall-clock
    correlation.
    """
    conn_id: str
    received_at: float
    market_ticker: str
    sequence: int
    payload: dict[str, Any]
    received_at_ms: int = field(default_factory=_now_ms)


@dataclass(frozen=True, slots=True)
class Rejected:
    """A frame that was filtered out, kept as a counter."""
    conn_id: str
    received_at: float
    reason: RejectionReason
    detail: str = ""
