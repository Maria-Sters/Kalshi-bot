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
from phantom.execution.risk_validator import RiskValidator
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

    `strike_usd` (Sprint 4 Day 8) is the per-market strike, exposed to
    the strategy via `MarketView.strike_usd`. KXBTC T-prefix can recover
    this from the ticker string via `parse_btc_threshold`; KXBTC15M
    cannot (strike lives in `floor_strike` on the Kalshi market record).
    Loaders that have the strike available should populate this field;
    when None, strategies fall back to ticker-string parsing for
    backward compatibility with the T-prefix path.

    `cap_strike_usd` (Sprint 5 Day 8) marks B-prefix range bins: when
    set, `strike_usd` is the bin floor (inclusive) and `cap_strike_usd`
    is the bin cap (exclusive). The loader computes `resolution` using
    the range predicate `floor <= S_T < cap`. When None, the market is
    a single-threshold T-prefix / KXBTC15M style and resolution is
    `final_btc > strike_usd`.
    """
    market_ticker: str
    window_open_at: float
    window_close_at: float
    ticks: tuple[TickPoint, ...]
    external_at_open: ExternalSnapshot
    resolution: Literal["yes", "no", "unresolved"]
    strike_usd: float | None = None
    cap_strike_usd: float | None = None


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
        strike_usd=window.strike_usd,
        cap_strike_usd=window.cap_strike_usd,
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
    risk_validator: RiskValidator | None = None,
) -> tuple[tuple[TradeRecord, ...], int, int, int]:
    """Replay one window. Returns (trades, decisions, skips, fills).

    `trades` is empty if no entry ever filled. With a multi-leg exit
    ladder (Sprint 3 Day 6), one window can produce up to N+1 trades
    (one per filled leg + one for any held-to-resolution remainder).
    Single-exit and held-to-resolution windows are the N=1 special
    cases.

    If `risk_validator` is provided, every action emitted by the
    strategy is routed through `validator.apply()` before processing.
    Rejected `EnterLimit`s become `NoOp(reason="risk_...")` and count
    as skips, not decisions. Realized PnL is fed back to the validator
    at end-of-window so the daily-loss cap can fire on subsequent
    windows.
    """
    sim = FillSimulator()
    entry: SimulatedFillRecord | None = None
    exit_fills: list[SimulatedFillRecord] = []
    decisions = skips = fill_count = 0

    def _process_actions(actions: tuple, _ts: float) -> None:
        nonlocal decisions, skips
        for raw in actions:
            a = risk_validator.apply(raw) if risk_validator is not None else raw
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
            elif record.action == "sell" and entry is not None:
                # Every sell fill is a ladder leg (or the lone single-exit).
                exit_fills.append(record)
            # Notify the strategy of the fill. Type 1 ignores sell fills via
            # `Fill.action`; older Sprint 2 strategies treated every fill as
            # an entry partial — they keep doing that with the default
            # action="buy" but new strategies can branch.
            fill_event = Fill(
                order_id=sf.order_id,
                client_order_id=sf.client_order_id,
                market_ticker=window.market_ticker,
                side=sf.side,
                price_cents=sf.price_cents,
                count=sf.count,
                ts=sf.ts,
                action=sf.action,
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

    # 4. Compute PnL. With multi-leg exits, each filled leg becomes its own
    # TradeRecord (outcome="exited_early"); any unsold remainder resolves
    # at the window's outcome.
    if entry is None:
        return (), decisions, skips, fill_count

    trades: list[TradeRecord] = []
    entry_fee_per_contract = fee_model.per_contract_cents(entry.price_cents)
    sold_count = sum(sf.count for sf in exit_fills)
    held_count = entry.count - sold_count

    # One TradeRecord per filled exit leg.
    for sf in exit_fills:
        exit_price = sf.price_cents
        fees = (
            entry_fee_per_contract + fee_model.per_contract_cents(exit_price)
        ) * sf.count
        # Bought at entry.price_cents, sold at exit_price (both in side-equivalent
        # cents — same formula for YES and NO; see Sprint 2 comment in original).
        pnl = (exit_price - entry.price_cents) * sf.count - fees
        trades.append(TradeRecord(
            market_ticker=window.market_ticker,
            side=entry.side,
            entry_price_cents=entry.price_cents,
            exit_price_cents=exit_price,
            count=sf.count,
            fees_cents=fees,
            pnl_cents=pnl,
            outcome="exited_early",
            entered_at=entry.ts,
            closed_at=window.window_close_at,
        ))

    # One TradeRecord for any held-to-resolution remainder.
    if held_count > 0:
        outcome: Literal["win_at_close", "loss_at_close", "exited_early"]
        fees = entry_fee_per_contract * held_count
        if window.resolution == "unresolved":
            outcome = "exited_early"
            exit_price = entry.price_cents
            pnl = -fees
        elif window.resolution == entry.side:
            outcome = "win_at_close"
            exit_price = 100
            pnl = (100 - entry.price_cents) * held_count - fees
        else:
            outcome = "loss_at_close"
            exit_price = 0
            pnl = (0 - entry.price_cents) * held_count - fees
        trades.append(TradeRecord(
            market_ticker=window.market_ticker,
            side=entry.side,
            entry_price_cents=entry.price_cents,
            exit_price_cents=exit_price,
            count=held_count,
            fees_cents=fees,
            pnl_cents=pnl,
            outcome=outcome,
            entered_at=entry.ts,
            closed_at=window.window_close_at,
        ))

    # Feed realized PnL to the validator at end-of-window. record_loss_cents
    # takes positive=loss, negative=win; trade.pnl_cents is the opposite,
    # so we negate. This updates the daily-loss state so the next window's
    # entries see the running total (cap fires across window boundaries).
    if risk_validator is not None:
        for trade in trades:
            risk_validator.record_loss_cents(round(-trade.pnl_cents))

    return tuple(trades), decisions, skips, fill_count


def run_backtest(
    windows: Sequence[BacktestWindow],
    strategy_factory: Callable[[], Strategy],
    *,
    fee_model: KalshiFeeModel | None = None,
    risk_validator: RiskValidator | None = None,
) -> BacktestResult:
    """Replay each window through a fresh strategy; aggregate the results.

    With multi-leg exit ladders (Sprint 3 Day 7), one window can produce
    multiple TradeRecords — one per filled leg plus one for any held
    remainder. Single-exit and held-to-resolution windows produce
    exactly one TradeRecord each, matching Sprint 2 behavior.

    `risk_validator` is shared across all windows (one instance for the
    whole backtest run) so its daily-loss state accumulates across the
    sequence. Pass `None` (default) for the original Sprint 2 behavior
    — every action passes through unchecked.
    """
    model = fee_model or DEFAULT_FEE_MODEL
    trades: list[TradeRecord] = []
    decisions = skips = fills = 0
    for window in windows:
        strat = strategy_factory()
        window_trades, d, s, f = _replay_one_window(window, strat, model, risk_validator)
        decisions += d
        skips += s
        fills += f
        trades.extend(window_trades)
    return BacktestResult(
        windows_replayed=len(windows),
        decisions=decisions,
        skips=skips,
        fills=fills,
        trades=tuple(trades),
    )
