"""Strategy Protocol — the single contract a strategy must satisfy.

Event-driven: the runner calls `on_event(event, view)` and the strategy
returns a tuple of actions. State lives on `self`. The strategy IS the
state machine; no hidden globals.

`Strategy` is a Protocol, not an ABC. Concrete strategies don't need to
inherit — they just need to expose the right methods. This is friendlier
to functional implementations and to test doubles.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from phantom.strategy.actions import Action
from phantom.strategy.events import Event
from phantom.strategy.view import MarketView


@dataclass(frozen=True, slots=True)
class SkipReason:
    """Returned when a strategy declines to act on an event.

    Captured in the backtest log so every skip is auditable. Reason codes
    are strategy-specific strings (e.g. "entry_above_85c_cap",
    "external_feed_unhealthy", "spread_too_wide").
    """
    code: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class StrategyReport:
    """End-of-window summary from a strategy.

    The runner journals this for post-window analysis. Strategies populate
    `notes` with arbitrary kv pairs for debugging.
    """
    market_ticker: str
    decisions: int
    skips: int
    notes: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class Strategy(Protocol):
    """The contract every strategy implements.

    Implementations should be:
      - Synchronous (no async). Backtest must be able to call them directly.
      - Self-contained (no imports of asyncio, kalshi.rest, kalshi.pool).
        Enforced by tests/test_strategy_no_forbidden_imports.py.
      - Deterministic given the same event sequence + view sequence. This
        is what makes backtest == live.
    """

    name: str

    def on_event(self, event: Event, view: MarketView) -> tuple[Action, ...]:
        """Process one event, return zero or more Actions.

        An empty tuple is a valid "do nothing" response. To record a
        deliberate skip with a reason, return `(NoOp(reason=...),)`.
        """
        ...

    def on_window_close(self, view: MarketView) -> StrategyReport:
        """Emit an end-of-window report for journaling.

        Called after the final `WindowClose` event; strategies may also
        clear any per-window state here.
        """
        ...
