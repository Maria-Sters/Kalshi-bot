"""B-prefix alpha-source strategy — Strategy-Protocol wrapper around the gate.

Wraps `phantom.strategy.b_prefix_alpha.evaluate_gate` for use in the
event-driven harness (`phantom.backtest.harness`) and the live mode
adapter. Same gate, same code path, exercised in backtest and live.

Behavior:
  - At WindowOpen: cache the bin's floor/cap (from `view.strike_usd` +
    `view.cap_strike_usd`), the consensus spot (from `view.external.
    price`), and compute the realized vol from `view.external.
    recent_prices` (last N consensus 1m closes). If any of these are
    missing/degenerate, emit a NoOp skip; no entry will be attempted
    for the window.
  - On each Tick: if no position yet, call `evaluate_gate` with the
    cached spot+sigma + current view.yes_bid/yes_ask + remaining
    seconds_to_close. On a GateDecision, emit an EnterLimit at the
    decided price; on a GateSkip, emit a NoOp(reason).
  - On Fill: mark the position taken. The v1 strategy HOLDS TO
    SETTLEMENT (no active exit ladder) — the original analysis used
    held-to-resolution PnL, so this matches.
  - On WindowClose: clear per-window state.

Notes:
  - The cached spot is open-time (approximation). In the backtest
    harness, view.external doesn't update per-tick, so this strategy
    uses the window-open spot throughout. In live mode, a future
    adapter extension can refresh spot per tick — same Strategy code.
  - The cached sigma is also open-time, computed from the prior 30
    min of consensus closes. Vol is much slower-moving than spot, so
    the once-per-window cache is reasonable.
  - For backtest compatibility, this strategy requires the loader to
    populate `view.external.recent_prices` with at least N consensus
    1m closes (where N >= min_vol_samples). The current
    `kalshi_db` loader returns `recent_prices=()`; a parallel commit
    extends it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from phantom.signals.realized_vol import realized_volatility
from phantom.strategy.actions import Action, EnterLimit, NoOp
from phantom.strategy.b_prefix_alpha import (
    DEFAULT_GATE_CONFIG,
    GateConfig,
    GateDecision,
    GateSkip,
    evaluate_gate,
)
from phantom.strategy.base import StrategyReport
from phantom.strategy.events import (
    Event,
    Fill,
    Tick,
    WindowClose,
    WindowOpen,
)
from phantom.strategy.view import MarketView


@dataclass(slots=True)
class _CachedState:
    """Per-window state derived at WindowOpen and reused across ticks."""
    floor: float
    cap: float
    spot: float
    sigma: float


@dataclass(slots=True)
class _OpenPosition:
    """Per-window position tracking. One-trade-per-window discipline."""
    side: Literal["yes", "no"]
    entry_price_cents: int


class BPrefixAlphaStrategy:
    """B-prefix range-bin alpha-source strategy implementing the `Strategy`
    Protocol.

    Constructor takes a `GateConfig` (defaults to the refined HANDOFF
    guards) plus `size_per_entry` and `vol_lookback_minutes` (used when
    selecting how many recent prices to require). The strategy is
    intended to be constructed fresh per market in the runner's
    strategy_factory.
    """

    name = "b_prefix_alpha"

    def __init__(
        self,
        *,
        config: GateConfig | None = None,
        size_per_entry: int = 1,
        min_vol_samples: int = 10,
        interval_seconds: float = 60.0,
    ) -> None:
        if size_per_entry < 1:
            raise ValueError(
                f"size_per_entry must be >= 1, got {size_per_entry}"
            )
        if min_vol_samples < 2:
            raise ValueError(
                f"min_vol_samples must be >= 2, got {min_vol_samples}"
            )
        if interval_seconds <= 0:
            raise ValueError(
                f"interval_seconds must be > 0, got {interval_seconds}"
            )
        self._config = config or DEFAULT_GATE_CONFIG
        self._size = size_per_entry
        self._min_vol_samples = min_vol_samples
        self._interval_seconds = interval_seconds
        self._cached: _CachedState | None = None
        self._position: _OpenPosition | None = None
        self._open_skip: str | None = None
        self._decisions = 0
        self._skips = 0
        self._cid_seq = 0

    # ---------- Strategy Protocol ----------

    def on_event(self, event: Event, view: MarketView) -> tuple[Action, ...]:
        if isinstance(event, WindowOpen):
            return self._on_window_open(view)
        if isinstance(event, Tick):
            return self._on_tick(view)
        if isinstance(event, Fill):
            return self._on_fill(event)
        if isinstance(event, WindowClose):
            self._cached = None
            self._position = None
            self._open_skip = None
            return ()
        return ()

    def on_window_close(self, view: MarketView) -> StrategyReport:
        report = StrategyReport(
            market_ticker=view.market_ticker,
            decisions=self._decisions,
            skips=self._skips,
            notes={
                "position_open": "1" if self._position is not None else "0",
                "open_skip": self._open_skip or "",
            },
        )
        self._cached = None
        self._position = None
        self._open_skip = None
        return report

    # ---------- window-open: cache spot + sigma ----------

    def _on_window_open(self, view: MarketView) -> tuple[Action, ...]:
        # Range bin requires both floor and cap.
        if view.strike_usd is None or view.cap_strike_usd is None:
            return self._skip_open("not_a_range_bin")
        if view.cap_strike_usd <= view.strike_usd:
            return self._skip_open("degenerate_bin")

        # External health.
        if not view.external.healthy:
            return self._skip_open("external_unhealthy")

        # Sigma from the prior N consensus 1m closes.
        prices = view.external.recent_prices
        if len(prices) < self._min_vol_samples:
            return self._skip_open(
                f"insufficient_vol_samples={len(prices)}"
            )
        sigma = realized_volatility(
            list(prices),
            interval_seconds=self._interval_seconds,
            min_samples=self._min_vol_samples,
        )
        if sigma is None or sigma <= 0:
            return self._skip_open("sigma_unestimable")

        # Cache state for the window.
        self._cached = _CachedState(
            floor=view.strike_usd,
            cap=view.cap_strike_usd,
            spot=view.external.price,
            sigma=sigma,
        )
        return ()

    # ---------- per-tick: apply the gate ----------

    def _on_tick(self, view: MarketView) -> tuple[Action, ...]:
        # If WindowOpen skipped the window, every tick is a no-op.
        if self._cached is None:
            return ()
        # One-trade-per-window.
        if self._position is not None:
            return ()

        result = evaluate_gate(
            yes_bid_cents=view.yes_bid_cents,
            yes_ask_cents=view.yes_ask_cents,
            spot_usd=self._cached.spot,
            sigma_annualized=self._cached.sigma,
            floor_usd=self._cached.floor,
            cap_usd=self._cached.cap,
            seconds_to_close=view.seconds_to_close,
            config=self._config,
        )
        if isinstance(result, GateSkip):
            self._skips += 1
            return (NoOp(reason=result.reason),)
        # Decision — emit EnterLimit on the gate's side.
        return self._emit_entry(result, view)

    def _emit_entry(
        self, decision: GateDecision, view: MarketView,
    ) -> tuple[Action, ...]:
        # Translate gate-side ("buy_yes" / "sell_yes") to Kalshi action
        # semantics. The harness EnterLimit takes side + action ("buy"
        # / "sell") + price. For SELL YES we buy NO at the equivalent
        # price (Kalshi convention: NO ask = 100 - YES bid).
        if decision.side == "buy_yes":
            side: Literal["yes", "no"] = "yes"
            price_cents = decision.entry_price_cents
        else:  # sell_yes → buy NO at 100 - yes_bid
            side = "no"
            price_cents = 100 - decision.entry_price_cents
        if not 1 <= price_cents <= 99:
            self._skips += 1
            return (NoOp(reason=f"invalid_entry_price={price_cents}"),)
        self._decisions += 1
        self._cid_seq += 1
        cid = f"{view.market_ticker}-bprefix-entry-{self._cid_seq}"
        return (
            EnterLimit(
                market_ticker=view.market_ticker,
                side=side,
                price_cents=price_cents,
                count=self._size,
                client_order_id=cid,
                action="buy",
            ),
        )

    # ---------- fills ----------

    def _on_fill(self, fill: Fill) -> tuple[Action, ...]:
        # Sprint 4-era harness emits buy fills (entries) and sell fills
        # (exits). v1 holds to settlement → ignore sell fills.
        if fill.action == "sell":
            return ()
        if self._position is None:
            self._position = _OpenPosition(
                side=fill.side,
                entry_price_cents=fill.price_cents,
            )
        # Held-to-settlement; no exit limit emitted.
        return ()

    # ---------- helpers ----------

    def _skip_open(self, reason: str) -> tuple[Action, ...]:
        """Skip the entire window at WindowOpen. Records the reason for
        diagnostics; per-tick handlers will then short-circuit because
        _cached is None."""
        self._skips += 1
        self._open_skip = reason
        return (NoOp(reason=f"window_open_skip:{reason}"),)
