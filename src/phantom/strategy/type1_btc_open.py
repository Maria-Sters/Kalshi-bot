"""Type 1 BTC window-open strategy.

Per the project owner's Polymarket playbook, Type 1 strategies bet at
window open based on external signals (Binance/Coinbase BTC direction
vs the Kalshi market's threshold), with strict entry-price gates.

This implementation:
  1. At WindowOpen, parses the BTC threshold from the Kalshi ticker.
  2. Reads the external (Binance+Coinbase consensus) BTC price.
  3. If BTC is materially above the threshold -> high P(YES); below -> high P(NO).
  4. Computes an entry on the appropriate side at the Kalshi best ask.
  5. Applies four gates:
       - external feed must be healthy
       - external must be > min_external_margin_pct from threshold (avoid coinflips)
       - entry price must be <= max_entry_price_cents (playbook 85c cap)
       - estimated confidence must beat required_win_rate(entry, fees) (breakeven math)
  6. On Fill, plans ONE exit sell at the target price.

Type 1 explicitly ignores mid-window Tick events — the entry decision is
made at WindowOpen and exits ride on the limit ladder.

Sprint 2 Day 4. Staggered exits (multi-leg ladders) ship in Sprint 3.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from phantom.strategy.actions import Action, EnterLimit, NoOp
from phantom.strategy.base import StrategyReport
from phantom.strategy.breakeven import (
    DEFAULT_FEE_CENTS,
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
from phantom.strategy.exits import ExitLadder
from phantom.strategy.tickers import parse_btc_threshold
from phantom.strategy.view import MarketView


@dataclass(frozen=True, slots=True)
class _OpenPosition:
    """Strategy-internal tracking of an open position. Cleared on WindowClose."""
    side: Literal["yes", "no"]
    entry_price_cents: int
    count: int
    target_exit_cents: int
    exit_order_placed: bool = False


def _confidence_from_margin(margin_pct: float, *, slope: float = 10.0,
                            cap: float = 0.95) -> float:
    """Estimate win probability from BTC's distance from threshold.

    Simple monotonic map: |margin_pct| of 0% → 50% confidence; |margin_pct|
    of 5% → near `cap`. Slope tunable — Sprint 2 Day 8's sweep will likely
    re-fit this against historical data.

    Returns a value in (0.5, cap].
    """
    base = 0.50 + abs(margin_pct) * slope
    return min(cap, max(0.50, base))


class Type1BtcWindowOpen:
    """Window-open directional strategy. Implements `Strategy` Protocol.

    Parameters all have sane defaults from the playbook; Sprint 2 Day 8
    will sweep them. Construct fresh per market — the strategy is the
    state machine for its assigned market.
    """

    name = "type1_btc_window_open"

    def __init__(
        self,
        *,
        max_entry_price_cents: int = 85,
        min_external_margin_pct: float = 0.005,   # 0.5% min BTC margin
        max_spread_cents: int = 10,
        size_per_entry: int = 1,
        fee_cents: float = DEFAULT_FEE_CENTS,
        target_exit_cents: int = 100,             # exit at full resolution
        confidence_cap: float = 0.95,
        confidence_slope: float = 10.0,
        exit_ladder: ExitLadder | None = None,
        forbidden_utc_hours: frozenset[int] | None = None,
    ) -> None:
        if not 1 <= max_entry_price_cents < 100:
            raise ValueError("max_entry_price_cents must be in 1..99")
        if min_external_margin_pct < 0:
            raise ValueError("min_external_margin_pct must be >= 0")
        if size_per_entry < 1:
            raise ValueError("size_per_entry must be >= 1")
        if not 1 <= target_exit_cents <= 100:
            raise ValueError("target_exit_cents must be in 1..100")
        if forbidden_utc_hours is not None:
            for h in forbidden_utc_hours:
                if not 0 <= h <= 23:
                    raise ValueError(
                        f"forbidden_utc_hours entries must be 0..23, got {h}"
                    )
        self._max_entry_cents = max_entry_price_cents
        self._min_margin = min_external_margin_pct
        self._max_spread = max_spread_cents
        self._size = size_per_entry
        self._fee_cents = fee_cents
        self._target_exit = target_exit_cents
        self._confidence_cap = confidence_cap
        self._confidence_slope = confidence_slope
        self._exit_ladder = exit_ladder
        self._forbidden_hours: frozenset[int] = (
            frozenset(forbidden_utc_hours)
            if forbidden_utc_hours is not None
            else frozenset()
        )
        self._position: _OpenPosition | None = None
        self._decisions = 0
        self._skips = 0
        self._next_cid_seq = 0

    # ---- Strategy Protocol ----

    def on_event(self, event: Event, view: MarketView) -> tuple[Action, ...]:
        if isinstance(event, WindowOpen):
            return self._on_window_open(view)
        if isinstance(event, Fill):
            return self._on_fill(event, view)
        if isinstance(event, OrderRejected):
            return self._on_order_rejected(event)
        if isinstance(event, WindowClose):
            self._position = None
            return ()
        # Type 1 explicitly ignores mid-window Tick events.
        if isinstance(event, Tick):
            return ()
        return ()

    def on_window_close(self, view: MarketView) -> StrategyReport:
        report = StrategyReport(
            market_ticker=view.market_ticker,
            decisions=self._decisions,
            skips=self._skips,
            notes={
                "position_open": "1" if self._position is not None else "0",
                "exit_placed": "1" if (
                    self._position is not None and self._position.exit_order_placed
                ) else "0",
            },
        )
        self._position = None
        return report

    # ---- entry decision ----

    def _on_window_open(self, view: MarketView) -> tuple[Action, ...]:
        # 1. Resolve strike. Prefer view.strike_usd (populated by the
        # loader/runner from authoritative source — required for KXBTC15M
        # since its strike isn't in the ticker string). Fall back to
        # parse_btc_threshold(ticker) for KXBTC T-prefix backward compat
        # and for older test fixtures that don't set strike_usd.
        strike_usd: float | None = view.strike_usd
        if strike_usd is None:
            parsed = parse_btc_threshold(view.market_ticker)
            if parsed is None:
                return self._skip("unparseable_ticker", view.market_ticker)
            strike_usd = parsed.threshold_usd
        if strike_usd <= 0:
            return self._skip("invalid_strike", f"strike_usd={strike_usd}")

        # 2. Regime guard (Sprint 4 Day 8 Step 6). When the strategy is
        # configured with a `forbidden_utc_hours` set, skip entries whose
        # window-open UTC hour falls in that set. This is the inline
        # counterpart to the post-hoc cohort gate: instead of letting the
        # strategy trade through known-bleed regimes and rejecting the
        # config afterward, refuse the entry up front. UTC hour-of-day
        # matches the bucketing used by `split_by_hour_of_day`.
        if self._forbidden_hours:
            utc_hour = datetime.fromtimestamp(view.now, tz=UTC).hour
            if utc_hour in self._forbidden_hours:
                return self._skip(
                    "regime_forbidden_hour",
                    f"utc_hour={utc_hour:02d}",
                )

        # 3. External health
        if not view.external.healthy:
            return self._skip("external_unhealthy", "")

        # 3. Margin
        ext = view.external.price
        margin_pct = (ext - strike_usd) / strike_usd
        if abs(margin_pct) < self._min_margin:
            return self._skip(
                "external_too_close_to_threshold",
                f"margin_pct={margin_pct:.4f} min={self._min_margin}",
            )

        # 4. Determine direction and target Kalshi entry price
        side: Literal["yes", "no"] = "yes" if margin_pct > 0 else "no"
        if side == "yes":
            entry_price = view.yes_ask_cents
        else:
            # Buying NO costs (100 - yes_bid) on Kalshi (because YES_bid + NO_ask = 100).
            if view.yes_bid_cents is None:
                return self._skip("no_yes_bid_for_no_side", "")
            entry_price = 100 - view.yes_bid_cents

        if entry_price is None or entry_price < 1:
            return self._skip("invalid_entry_price", str(entry_price))

        # 5. Spread gate
        if view.spread_cents is None:
            return self._skip("no_spread_available", "")
        if view.spread_cents > self._max_spread:
            return self._skip("spread_too_wide", f"spread={view.spread_cents}")

        # 6. Hard cap (playbook 85c rule)
        if entry_price > self._max_entry_cents:
            return self._skip("entry_above_cap", f"entry={entry_price} cap={self._max_entry_cents}")

        # 7. Breakeven check using confidence estimate
        confidence = _confidence_from_margin(
            margin_pct, slope=self._confidence_slope, cap=self._confidence_cap,
        )
        try:
            req_wr = required_win_rate(
                entry_price, target_cents=self._target_exit, fee_cents=self._fee_cents,
            )
        except ValueError:
            return self._skip("required_wr_invalid", "")
        if confidence < req_wr:
            return self._skip(
                "confidence_below_required_wr",
                f"conf={confidence:.3f} req={req_wr:.3f}",
            )

        # All gates passed — mint cid, return the EnterLimit.
        self._decisions += 1
        cid = self._mint_cid(view.market_ticker, "entry")
        return (EnterLimit(
            market_ticker=view.market_ticker,
            side=side,
            price_cents=entry_price,
            count=self._size,
            client_order_id=cid,
            action="buy",
        ),)

    # ---- fill handling / exit planning ----

    def _on_fill(self, fill: Fill, view: MarketView) -> tuple[Action, ...]:
        """When the entry fills, plan exit orders.

        With `exit_ladder=None` (default), behaves as Sprint 2: one sell
        at `target_exit_cents`. With a ladder set, emits one sell per
        leg, apportioned via `ExitLadder.allocate`. Legs priced at 100c
        are "hold to resolution" — no order placed.

        Sell-side fills (the legs we placed) are ignored here — the
        runner handles exit-side PnL accounting. Sprint 2's behavior is
        preserved because Fill defaults `action="buy"` when not set.
        """
        if fill.action == "sell":
            return ()
        if self._position is not None:
            # Subsequent entry partial fills — just update count.
            # Sprint 3 will refine this; for now keep simple bookkeeping.
            self._position = _OpenPosition(
                side=self._position.side,
                entry_price_cents=self._position.entry_price_cents,
                count=self._position.count + fill.count,
                target_exit_cents=self._position.target_exit_cents,
                exit_order_placed=self._position.exit_order_placed,
            )
            return ()

        # First fill on this window — record state and plan exit(s).
        self._position = _OpenPosition(
            side=fill.side,
            entry_price_cents=fill.price_cents,
            count=fill.count,
            target_exit_cents=self._target_exit,
            exit_order_placed=False,
        )
        if self._exit_ladder is not None:
            return self._plan_ladder_exits(fill, view)
        return self._plan_single_exit(fill, view)

    def _plan_single_exit(self, fill: Fill, view: MarketView) -> tuple[Action, ...]:
        """Sprint 2 single-exit path. Kept verbatim for backward compat."""
        # For YES side: sell YES at target. For NO side: sell NO at (100 - target).
        exit_price = self._target_exit if fill.side == "yes" else 100 - self._target_exit
        if not 1 <= exit_price <= 99:
            # Target=100 means hold to resolution — no exit order; runner resolves.
            return ()
        cid = self._mint_cid(view.market_ticker, "exit")
        assert self._position is not None  # set by _on_fill
        self._position = _OpenPosition(
            side=self._position.side,
            entry_price_cents=self._position.entry_price_cents,
            count=self._position.count,
            target_exit_cents=self._position.target_exit_cents,
            exit_order_placed=True,
        )
        return (EnterLimit(
            market_ticker=view.market_ticker,
            side=fill.side,
            price_cents=exit_price,
            count=fill.count,
            client_order_id=cid,
            action="sell",
        ),)

    def _plan_ladder_exits(self, fill: Fill, view: MarketView) -> tuple[Action, ...]:
        """Emit one EnterLimit(sell) per ladder leg with a tradeable price.

        Legs priced at 100c are "hold to resolution" — they consume their
        share of the position but don't emit an order. If every leg is at
        100c, no orders are emitted (matches single-exit target=100 case).
        """
        assert self._exit_ladder is not None  # entered via _on_fill
        leg_counts = self._exit_ladder.allocate(fill.count)
        actions: list[Action] = []
        any_placed = False
        for leg, leg_count in zip(self._exit_ladder.legs, leg_counts, strict=True):
            if leg_count == 0:
                continue  # rounding eliminated this leg's share
            # Same YES/NO mirroring as single-exit.
            exit_price = leg.price_cents if fill.side == "yes" else 100 - leg.price_cents
            if not 1 <= exit_price <= 99:
                # 100c leg → hold-to-resolution for this share; no order.
                continue
            cid = self._mint_cid(view.market_ticker, "exit")
            actions.append(EnterLimit(
                market_ticker=view.market_ticker,
                side=fill.side,
                price_cents=exit_price,
                count=leg_count,
                client_order_id=cid,
                action="sell",
            ))
            any_placed = True
        assert self._position is not None  # set by _on_fill
        self._position = _OpenPosition(
            side=self._position.side,
            entry_price_cents=self._position.entry_price_cents,
            count=self._position.count,
            target_exit_cents=self._position.target_exit_cents,
            exit_order_placed=any_placed,
        )
        return tuple(actions)

    def _on_order_rejected(self, event: OrderRejected) -> tuple[Action, ...]:
        self._skips += 1
        return (NoOp(reason=f"order_rejected:{event.reason}"),)

    # ---- helpers ----

    def _skip(self, code: str, detail: str) -> tuple[Action, ...]:
        self._skips += 1
        return (NoOp(reason=f"{code}:{detail}"),)

    def _mint_cid(self, market_ticker: str, kind: str) -> str:
        self._next_cid_seq += 1
        return f"t1-{market_ticker}-{kind}-{self._next_cid_seq:04d}"

    # ---- inspection (for tests / dashboards) ----

    @property
    def open_position(self) -> _OpenPosition | None:
        return self._position

    @property
    def decision_count(self) -> int:
        return self._decisions

    @property
    def skip_count(self) -> int:
        return self._skips
