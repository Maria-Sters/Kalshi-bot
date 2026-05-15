"""Translates Sprint 1 `AcceptedTick` stream into Sprint 2 strategy events.

Sprint 4 Day 6. The Sprint 1 pool produces `AcceptedTick` frames (post
6-layer filtering); the Sprint 2 strategy consumes `WindowOpen` / `Tick`
/ `WindowClose` events. This adapter bridges them with per-market state
tracking:

  - **WindowOpen** fires on the first `AcceptedTick` for a market_ticker
    we haven't seen, paired with the same tick's `Tick` event. The
    ticker must parse as a T-prefix KXBTC market (B-prefix range markets
    and non-KXBTC series are dropped).
  - **Tick** fires for every accepted frame, including the first.
  - **WindowClose** fires from `check_for_window_close()` when the
    injected wall clock passes the market's `window_close_at`. The
    adapter doesn't read the wall clock on every tick — callers invoke
    `check_for_window_close()` on a timer (typically once per second
    in production).

The adapter is **synchronous** by design. The async glue (queue
consumption + view building + strategy dispatch) lives in the Sprint 5
live runner; the adapter is the testable translation layer beneath it.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from phantom.backtest.loaders.kalshi_db import datehour_to_close_ms
from phantom.kalshi.pool.frame import AcceptedTick
from phantom.strategy.events import Event, Tick, WindowClose, WindowOpen
from phantom.strategy.tickers import parse_btc_threshold

DEFAULT_WINDOW_SECONDS = 3600  # Kalshi KXBTC settles hourly


@dataclass(slots=True)
class _MarketState:
    """Per-market tracking state."""
    market_ticker: str
    window_open_at: float       # epoch seconds (decoded from ticker)
    window_close_at: float      # epoch seconds (decoded from ticker)
    last_sequence: int
    seen_ticks: int = 0
    closed: bool = False


def _safe_int(value: object) -> int | None:
    """Coerce a JSON-ish value to int, returning None on failure."""
    if value is None:
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class PoolStrategyAdapter:
    """Stateful translator from AcceptedTick stream to strategy events.

    Construct once per pool subscription. Inject a `clock` callable that
    returns epoch seconds (defaults to `time.time`) for both the `Tick.ts`
    field and `check_for_window_close` timing — tests use a fixed clock
    to assert behavior deterministically.

    `window_seconds` matches Kalshi KXBTC's hourly cadence by default.
    Other series (KXSPX, KXNASDAQ100, etc.) are silently dropped by the
    parser today; future strategies handling those series will need
    their own parser + adapter or this adapter will need extending.
    """
    window_seconds: int = DEFAULT_WINDOW_SECONDS
    clock: Callable[[], float] = field(default=time.time)
    _markets: dict[str, _MarketState] = field(default_factory=dict)

    # ---- public API ----

    def translate(self, tick: AcceptedTick) -> tuple[Event, ...]:
        """Process one `AcceptedTick`; return the strategy events to fire.

        Behavior:
          - First tick for a new (parseable) KXBTC market → (WindowOpen, Tick).
          - Subsequent tick for an open market → (Tick,).
          - Tick for an already-closed market → ().
          - Tick for a non-KXBTC or B-prefix ticker → ().
          - Tick with missing/non-numeric bid/ask → (Tick,) with None fields
            (the strategy decides what to do; Type 1 typically skips).
        """
        market_ticker = tick.market_ticker
        events: list[Event] = []

        state = self._markets.get(market_ticker)
        if state is None:
            # First time we've seen this market. Try to onboard it.
            parsed = parse_btc_threshold(market_ticker)
            if parsed is None:
                # Not a T-prefix KXBTC market — drop the tick entirely.
                return ()
            close_ms = datehour_to_close_ms(parsed.datehour)
            if close_ms is None:
                # Ticker parsed but datehour didn't — drop.
                return ()
            close_at = close_ms / 1000.0
            open_at = close_at - self.window_seconds
            state = _MarketState(
                market_ticker=market_ticker,
                window_open_at=open_at,
                window_close_at=close_at,
                last_sequence=tick.sequence,
            )
            self._markets[market_ticker] = state
            events.append(WindowOpen(
                market_ticker=market_ticker,
                window_open_at=open_at,
                window_close_at=close_at,
            ))

        if state.closed:
            # Market already emitted WindowClose; drop further ticks.
            return tuple(events)

        msg = tick.payload.get("msg") if isinstance(tick.payload, dict) else None
        msg_dict = msg if isinstance(msg, dict) else {}
        events.append(Tick(
            market_ticker=market_ticker,
            ts=self.clock(),
            sequence=tick.sequence,
            yes_bid_cents=_safe_int(msg_dict.get("yes_bid")),
            yes_ask_cents=_safe_int(msg_dict.get("yes_ask")),
        ))
        state.last_sequence = tick.sequence
        state.seen_ticks += 1
        return tuple(events)

    def check_for_window_close(self) -> tuple[Event, ...]:
        """Emit `WindowClose` for any tracked market whose close_at has passed.

        Marks the market closed internally so subsequent `translate(...)`
        calls drop further ticks. The runner is expected to call this
        periodically (e.g., from a 1Hz tick) — calling more often is
        fine; calling less often risks late `WindowClose` events.

        `resolution` is `"unresolved"` because the adapter doesn't see
        settlement frames. The Sprint 5 runner will overwrite this from
        Kalshi's settlement message when it arrives.
        """
        now = self.clock()
        events: list[Event] = []
        for state in self._markets.values():
            if state.closed:
                continue
            if now >= state.window_close_at:
                events.append(WindowClose(
                    market_ticker=state.market_ticker,
                    closed_at=state.window_close_at,
                    resolution="unresolved",
                ))
                state.closed = True
        return tuple(events)

    def forget(self, market_ticker: str) -> None:
        """Drop the market's state. Used after `WindowClose` was processed.

        Idempotent: forgetting an untracked market is a no-op.
        """
        self._markets.pop(market_ticker, None)

    # ---- inspection (for tests / dashboards) ----

    @property
    def tracked_markets(self) -> int:
        return len(self._markets)

    @property
    def closed_markets(self) -> int:
        return sum(1 for s in self._markets.values() if s.closed)

    def state_for(self, market_ticker: str) -> _MarketState | None:
        """Return a snapshot of the per-market state (or None if untracked)."""
        return self._markets.get(market_ticker)
