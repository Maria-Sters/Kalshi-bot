"""Event-driven backtest harness.

`run_backtest(windows, strategy_factory, fee_model)` replays each
`BacktestWindow` through a fresh strategy, simulating fills via
`FillSimulator`, and aggregates per-trade PnL into a `BacktestResult`.

Replay order per window:
    1. Build initial MarketView from window-open snapshot.
    2. Emit WindowOpen → collect strategy actions.
    3. For each tick:
        a. Submit any new orders to the simulator.
        b. Emit Tick → collect strategy actions (Type 1 typically ignores).
        c. Submit any new orders the strategy returned.
        d. Run simulator.step() → emit Fill events back to the strategy.
    4. Emit WindowClose with resolution.
    5. Realize PnL: if position is open at close, resolve at 100c (win) or 0c (loss).

PnL formula (per contract):
    payout = 100 if (position-side matches resolution) else 0   # at WindowClose
    payout = exit_price_cents                                    # if exit limit filled mid-window
    pnl_cents = (payout - entry_price_cents) - fees

Sprint 2 keeps it simple: full fills, no partials, no slippage, single
tick latency. Sprint 3+ refines.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from phantom.backtest.fills import FillSimulator
from phantom.execution.fee_model import DEFAULT_FEE_MODEL, KalshiFeeModel
from phantom.strategy.actions import CancelOrder, EnterLimit, NoOp
from phantom.strategy.base import Strategy
from phantom.strategy.events import Fill, Tick, WindowClose, WindowOpen
from phantom.strategy.view import ExternalSnapshot, MarketView, PositionView


@dataclass(frozen=True, slots=True)
class TickPoint:
    """One historical tick: time and book snapshot."""
    ts: float
    yes_bid_cents: int | None
    yes_ask_cents: int | None
    sequence: int = 0


@dataclass(frozen=True, slots=True)
class BacktestWindow:
    """One historical window — input to `run_backtest`.

    `resolution` is the ground truth at close: "yes" or "no". For
    unresolved markets (rare in backtests), use "unresolved" and the
    harness will not attempt to realize PnL.
    """
    market_ticker: str
    window_open_at: float
    window_close_at: float
    ticks: tuple[TickPoint, ...]
    external_at_open: ExternalSnapshot
    resolution: Literal["yes", "no", "unresolved"]


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """One trade resolved by the backtest — entry, optional exit, PnL."""
    market_ticker: str
    side: Literal["yes", "no"]
    entry_price_cents: int
    exit_price_cents: int        # 100 if held to win, 0 if held to loss, else exit limit
    count: int
    fees_cents: float
    pnl_cents: float
    outcome: Literal["win_at_close", "loss_at_close", "exited_early"]
    entered_at: float
    closed_at: float


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Aggregate result of running a backtest over multiple windows."""
    windows_replayed: int
    decisions: int = 0
    skips: int = 0
    fills: int = 0
    trades: tuple[TradeRecord, ...] = field(default_factory=tuple)

    @property
    def total_pnl_cents(self) -> float:
        return sum(t.pnl_cents for t in self.trades)

    @property
    def total_fees_cents(self) -> float:
        return sum(t.fees_cents for t in self.trades)

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        wins = sum(1 for t in self.trades if t.outcome == "win_at_close")
        return wins / len(self.trades)

    @property
    def trade_count(self) -> int:
        return len(self.trades)


def _view(
    window: BacktestWindow,
    tick: TickPoint | None,
    now: float,
    position: PositionView | None,
) -> MarketView:
    return MarketView(
        market_ticker=window.market_ticker,
        yes_bid_cents=tick.yes_bid_cents if tick else None,
        yes_ask_cents=tick.yes_ask_cents if tick else None,
        window_open_at=window.window_open_at,
        window_close_at=window.window_close_at,
        now=now,
        recent_kalshi_ticks=(),
        external=window.external_at_open,
        position=position,
    )


def _position_from(entry: SimulatedFillRecord | None) -> PositionView | None:
    if entry is None:
        return None
    return PositionView(
        side=entry.side,
        entry_price_cents=entry.price_cents,
        count=entry.count,
        entered_at=entry.ts,
        target_exit_cents=None,
    )


@dataclass(slots=True)
class SimulatedFillRecord:
    """Internal: what we track per window about a fill."""
    side: Literal["yes", "no"]
    action: Literal["buy", "sell"]
    price_cents: int
    count: int
    ts: float
    client_order_id: str


def _replay_one_window(
    window: BacktestWindow,
    strategy: Strategy,
    fee_model: KalshiFeeModel,
) -> tuple[TradeRecord | None, int, int, int]:
    """Replay one window. Returns (trade, decisions, skips, fills).

    `trade` is None if no fill ever occurred or no entry was placed.
    """
    sim = FillSimulator()
    entry: SimulatedFillRecord | None = None
    exit_fill: SimulatedFillRecord | None = None
    decisions = skips = fill_count = 0

    def _process_actions(actions: tuple, _ts: float) -> None:
        nonlocal decisions, skips
        for a in actions:
            if isinstance(a, EnterLimit):
                decisions += 1
                sim.submit(a)
            elif isinstance(a, NoOp):
                skips += 1
            elif isinstance(a, CancelOrder):
                sim.cancel(a.order_id)
            # ReplaceOrder deferred — Sprint 3.

    # 1. WindowOpen at the first tick's snapshot (or empty if no ticks).
    first_tick = window.ticks[0] if window.ticks else None
    open_view = _view(window, first_tick, window.window_open_at, position=None)
    actions = strategy.on_event(
        WindowOpen(
            market_ticker=window.market_ticker,
            window_open_at=window.window_open_at,
            window_close_at=window.window_close_at,
        ),
        open_view,
    )
    _process_actions(actions, window.window_open_at)

    # 2. Process ticks.
    last_tick = first_tick
    for tick in window.ticks:
        last_tick = tick
        position_view = _position_from(entry) if entry is not None else None
        tick_view = _view(window, tick, tick.ts, position_view)

        tick_event = Tick(
            market_ticker=window.market_ticker,
            ts=tick.ts,
            sequence=tick.sequence,
            yes_bid_cents=tick.yes_bid_cents,
            yes_ask_cents=tick.yes_ask_cents,
        )
        actions = strategy.on_event(tick_event, tick_view)
        _process_actions(actions, tick.ts)

        # Simulate fills against this tick.
        sim_fills = sim.step(
            ts=tick.ts,
            yes_bid_cents=tick.yes_bid_cents,
            yes_ask_cents=tick.yes_ask_cents,
        )
        for sf in sim_fills:
            fill_count += 1
            record = SimulatedFillRecord(
                side=sf.side, action=sf.action, price_cents=sf.price_cents,
                count=sf.count, ts=sf.ts, client_order_id=sf.client_order_id,
            )
            if record.action == "buy" and entry is None:
                entry = record
            elif record.action == "sell" and entry is not None and exit_fill is None:
                exit_fill = record
            # Notify the strategy of the fill (may trigger exit planning).
            fill_event = Fill(
                order_id=sf.order_id,
                client_order_id=sf.client_order_id,
                market_ticker=window.market_ticker,
                side=sf.side,
                price_cents=sf.price_cents,
                count=sf.count,
                ts=sf.ts,
            )
            fill_actions = strategy.on_event(
                fill_event, _view(window, tick, tick.ts, _position_from(entry)),
            )
            _process_actions(fill_actions, tick.ts)

    # 3. WindowClose.
    close_view = _view(window, last_tick, window.window_close_at, _position_from(entry))
    strategy.on_event(
        WindowClose(
            market_ticker=window.market_ticker,
            closed_at=window.window_close_at,
            resolution=window.resolution if window.resolution != "unresolved" else "unresolved",
        ),
        close_view,
    )

    # 4. Compute trade PnL if we have an entry.
    trade: TradeRecord | None = None
    if entry is not None:
        if exit_fill is not None:
            # Exited early via a sell fill.
            exit_price = exit_fill.price_cents
            outcome: Literal["win_at_close", "loss_at_close", "exited_early"] = "exited_early"
            fees = (
                fee_model.per_contract_cents(entry.price_cents)
                + fee_model.per_contract_cents(exit_price)
            ) * entry.count
            # PnL: bought at entry, sold at exit. For yes-side: pnl = exit - entry.
            # For no-side: same (the position's value moves with no-side mid which is
            # 100-yes equivalent, but you bought at entry and sold at exit, both in
            # the no-side's own price space, so the formula is identical).
            pnl = (exit_price - entry.price_cents) * entry.count - fees
        else:
            # Held to resolution. Payout = 100c if side matches resolution, else 0.
            if window.resolution == "unresolved":
                # Couldn't realize — record at entry price (zero PnL minus fees).
                outcome = "exited_early"
                fees = fee_model.per_contract_cents(entry.price_cents) * entry.count
                exit_price = entry.price_cents
                pnl = -fees
            elif window.resolution == entry.side:
                outcome = "win_at_close"
                exit_price = 100
                fees = fee_model.per_contract_cents(entry.price_cents) * entry.count
                pnl = (100 - entry.price_cents) * entry.count - fees
            else:
                outcome = "loss_at_close"
                exit_price = 0
                fees = fee_model.per_contract_cents(entry.price_cents) * entry.count
                pnl = (0 - entry.price_cents) * entry.count - fees
        trade = TradeRecord(
            market_ticker=window.market_ticker,
            side=entry.side,
            entry_price_cents=entry.price_cents,
            exit_price_cents=exit_price,
            count=entry.count,
            fees_cents=fees,
            pnl_cents=pnl,
            outcome=outcome,
            entered_at=entry.ts,
            closed_at=window.window_close_at,
        )

    return trade, decisions, skips, fill_count


def run_backtest(
    windows: Sequence[BacktestWindow],
    strategy_factory: Callable[[], Strategy],
    *,
    fee_model: KalshiFeeModel | None = None,
) -> BacktestResult:
    """Replay each window through a fresh strategy; aggregate the results."""
    model = fee_model or DEFAULT_FEE_MODEL
    trades: list[TradeRecord] = []
    decisions = skips = fills = 0
    for window in windows:
        strat = strategy_factory()
        trade, d, s, f = _replay_one_window(window, strat, model)
        decisions += d
        skips += s
        fills += f
        if trade is not None:
            trades.append(trade)
    return BacktestResult(
        windows_replayed=len(windows),
        decisions=decisions,
        skips=skips,
        fills=fills,
        trades=tuple(trades),
    )
