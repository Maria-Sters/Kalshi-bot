"""Strategy interface for phantom-copy.

This package is intentionally **isolated from runtime concerns**: it must
not import `asyncio`, `phantom.kalshi.rest`, `phantom.kalshi.pool`, or
`time` (use `view.now` instead). A contract test in
`tests/test_strategy_no_forbidden_imports.py` walks the AST and fails on
any violation. This isolation is what guarantees backtest == live: the
same strategy class, given the same `MarketView` shape, produces the
same `Action` tuple regardless of whether the source is the live Pool
or the backtest harness.

See `docs/SPRINTS/sprint-2.md` for the architectural directive.
"""
from phantom.strategy.actions import (
    Action,
    CancelOrder,
    EnterLimit,
    NoOp,
    ReplaceOrder,
)
from phantom.strategy.base import SkipReason, Strategy, StrategyReport
from phantom.strategy.breakeven import (
    expected_value_cents,
    required_win_rate,
)
from phantom.strategy.events import (
    Event,
    Fill,
    OrderRejected,
    Tick,
    WindowClose,
    WindowOpen,
)
from phantom.strategy.view import (
    ExternalSnapshot,
    MarketView,
    PositionView,
    TickSummary,
)

__all__ = [
    "Action",
    "CancelOrder",
    "EnterLimit",
    "Event",
    "ExternalSnapshot",
    "Fill",
    "MarketView",
    "NoOp",
    "OrderRejected",
    "PositionView",
    "ReplaceOrder",
    "SkipReason",
    "Strategy",
    "StrategyReport",
    "Tick",
    "TickSummary",
    "WindowClose",
    "WindowOpen",
    "expected_value_cents",
    "required_win_rate",
]
