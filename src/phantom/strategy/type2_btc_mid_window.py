"""Type 2 BTC mid-window strategy (Sprint 5).

Sprint 5 follow-up to the Sprint 4 finding (Step 5 v2 sweep on full-window
KXBTC15M data): Type 1's window-open directional entry has no measurable
edge against Kalshi's efficiently-priced KXBTC15M markets at minute 0.
The v1 +41.35c result was a data-quality artifact of the page-cap (only
late-window trades captured); with the paginated v2 dataset showing full
mid-prices throughout each 15-min window, Type 1 produces 0-3 trades and
near-zero PnL.

Type 2 tests the next hypothesis from probe-3 (Sprint 4 Day 8):

  - **Tight-regime** markets (yes_mid at extremes by minute N) have already
    priced in the outcome; no edge for a directional bet. Skip them.
  - **Wide-regime** markets (yes_mid still in a 30-70c band at minute N)
    haven't fully priced in BTC's directional drift over the first N
    minutes. A directional bet at minute N captures the remaining-window
    convergence.

So: delay the entry decision to minute N (default 5 of the 15-min window),
require the regime to be wide, then apply the Type 1 directional gates
against the prevailing mid. The entry decision is made *at most once* per
window — on the first Tick at-or-after the minute-N mark.

Sprint 5+ extension candidates (not in this commit):
  - Use first-30s price velocity vs BTC drift as a second feature
  - Pre-empt the entry if the regime is decisively tight (e.g., mid pinned
    >85c by minute 2) instead of waiting for minute 5
  - Multi-leg ladder calibrated for the shorter (10-min) post-entry runway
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
    """Same map as Type 1: |margin| 0% -> 0.50, 5% -> near cap."""
    base = 0.50 + abs(margin_pct) * slope
    return min(cap, max(0.50, base))


class Type2BtcMidWindow:
    """Mid-window BTC directional strategy with a regime gate.

    Entry decision fires at most once per window, on the first Tick whose
    `view.now` is at or after `view.window_open_at + entry_after_seconds`
    (default 300 = minute 5 of a 15-min KXBTC15M window).

    Parameters mirror Type 1 where they make sense; the new ones are:

    - `entry_after_seconds`: how long to wait into the window before the
      single entry attempt. 300s = minute 5 of a 15-min KXBTC15M market;
      tunable for other series lengths.
    - `regime_min_yes_mid` / `regime_max_yes_mid`: the wide-regime band
      on yes_mid_cents (default 30-70). yes_mid outside this band at the
      entry tick -> tight-regime, skip with NoOp("regime_tight").

    Construct fresh per market — the strategy is the state machine for
    its assigned market.
    """

    name = "type2_btc_mid_window"

    def __init__(
        self,
        *,
        entry_after_seconds: int = 300,
        regime_min_yes_mid: int = 30,
        regime_max_yes_mid: int = 70,
        max_entry_price_cents: int = 70,
        min_external_margin_pct: float = 0.001,
        max_spread_cents: int = 10,
        size_per_entry: int = 1,
        fee_cents: float = DEFAULT_FEE_CENTS,
        target_exit_cents: int = 100,
        confidence_cap: float = 0.95,
        confidence_slope: float = 10.0,
        exit_ladder: ExitLadder | None = None,
        forbidden_utc_hours: frozenset[int] | None = None,
    ) -> None:
        if entry_after_seconds < 0:
            raise ValueError("entry_after_seconds must be >= 0")
        if not 1 <= max_entry_price_cents < 100:
            raise ValueError("max_entry_price_cents must be in 1..99")
        if min_external_margin_pct < 0:
            raise ValueError("min_external_margin_pct must be >= 0")
        if size_per_entry < 1:
            raise ValueError("size_per_entry must be >= 1")
        if not 1 <= target_exit_cents <= 100:
            raise ValueError("target_exit_cents must be in 1..100")
        if not (0 <= regime_min_yes_mid < regime_max_yes_mid <= 100):
            raise ValueError(
                f"regime band must satisfy 0 <= min < max <= 100, got "
                f"[{regime_min_yes_mid}, {regime_max_yes_mid}]"
            )
        if forbidden_utc_hours is not None:
            for h in forbidden_utc_hours:
                if not 0 <= h <= 23:
                    raise ValueError(
                        f"forbidden_utc_hours entries must be 0..23, got {h}"
                    )
        self._entry_after = entry_after_seconds
        self._regime_min = regime_min_yes_mid
        self._regime_max = regime_max_yes_mid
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
        self._attempted_entry: bool = False
        self._position: _OpenPosition | None = None
        self._decisions = 0
        self._skips = 0
        self._next_cid_seq = 0

    # ---- Strategy Protocol ----

    def on_event(self, event: Event, view: MarketView) -> tuple[Action, ...]:
        if isinstance(event, WindowOpen):
            # No entry at window-open — Type 2 waits until minute N.
            return ()
        if isinstance(event, Tick):
            return self._maybe_enter(view)
        if isinstance(event, Fill):
            return self._on_fill(event, view)
        if isinstance(event, OrderRejected):
            return self._on_order_rejected(event)
        if isinstance(event, WindowClose):
            self._position = None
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
                "attempted_entry": "1" if self._attempted_entry else "0",
            },
        )
        self._position = None
        return report

    # ---- entry decision ----

    def _maybe_enter(self, view: MarketView) -> tuple[Action, ...]:
        """One-shot entry attempt at-or-after the configured minute-N mark."""
        if self._attempted_entry:
            return ()
        if view.now < view.window_open_at + self._entry_after:
            return ()
        # First Tick at-or-after the cutoff — make the entry decision exactly once.
        self._attempted_entry = True
        return self._try_entry(view)

    def _try_entry(self, view: MarketView) -> tuple[Action, ...]:
        # 1. Resolve strike (same logic as Type 1).
        strike_usd: float | None = view.strike_usd
        if strike_usd is None:
            parsed = parse_btc_threshold(view.market_ticker)
            if parsed is None:
                return self._skip("unparseable_ticker", view.market_ticker)
            strike_usd = parsed.threshold_usd
        if strike_usd <= 0:
            return self._skip("invalid_strike", f"strike_usd={strike_usd}")

        # 2. Regime guard (Sprint 4 Day 8 Step 6) — same forbidden_utc_hours
        # mechanism as Type 1.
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

        # 4. Margin (BTC vs strike)
        ext = view.external.price
        margin_pct = (ext - strike_usd) / strike_usd
        if abs(margin_pct) < self._min_margin:
            return self._skip(
                "external_too_close_to_threshold",
                f"margin_pct={margin_pct:.4f} min={self._min_margin}",
            )

        # 5. Regime gate — Type 2's distinguishing feature. Yes_mid must be
        # in the configured wide-regime band. Outside band = tight regime,
        # outcome already priced in, no edge.
        yes_mid = view.mid_cents
        if yes_mid is None:
            return self._skip("no_mid_available", "")
        if not self._regime_min <= yes_mid <= self._regime_max:
            return self._skip(
                "regime_tight",
                f"yes_mid={yes_mid} band=[{self._regime_min},{self._regime_max}]",
            )

        # 6. Direction + entry price (same convention as Type 1).
        side: Literal["yes", "no"] = "yes" if margin_pct > 0 else "no"
        if side == "yes":
            entry_price = view.yes_ask_cents
        else:
            if view.yes_bid_cents is None:
                return self._skip("no_yes_bid_for_no_side", "")
            entry_price = 100 - view.yes_bid_cents

        if entry_price is None or entry_price < 1:
            return self._skip("invalid_entry_price", str(entry_price))

        # 7. Spread gate
        if view.spread_cents is None:
            return self._skip("no_spread_available", "")
        if view.spread_cents > self._max_spread:
            return self._skip("spread_too_wide", f"spread={view.spread_cents}")

        # 8. Hard cap on entry price
        if entry_price > self._max_entry_cents:
            return self._skip(
                "entry_above_cap",
                f"entry={entry_price} cap={self._max_entry_cents}",
            )

        # 9. Breakeven check using confidence estimate (same map as Type 1)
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

        # All gates passed — emit the EnterLimit.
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
    # Identical to Type 1's logic — exits are time-agnostic relative to entry.

    def _on_fill(self, fill: Fill, view: MarketView) -> tuple[Action, ...]:
        if fill.action == "sell":
            return ()
        if self._position is not None:
            self._position = _OpenPosition(
                side=self._position.side,
                entry_price_cents=self._position.entry_price_cents,
                count=self._position.count + fill.count,
                target_exit_cents=self._position.target_exit_cents,
                exit_order_placed=self._position.exit_order_placed,
            )
            return ()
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
        exit_price = self._target_exit if fill.side == "yes" else 100 - self._target_exit
        if not 1 <= exit_price <= 99:
            return ()
        cid = self._mint_cid(view.market_ticker, "exit")
        assert self._position is not None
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
        assert self._exit_ladder is not None
        leg_counts = self._exit_ladder.allocate(fill.count)
        actions: list[Action] = []
        any_placed = False
        for leg, leg_count in zip(self._exit_ladder.legs, leg_counts, strict=True):
            if leg_count == 0:
                continue
            exit_price = leg.price_cents if fill.side == "yes" else 100 - leg.price_cents
            if not 1 <= exit_price <= 99:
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
        assert self._position is not None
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
        return f"t2-{market_ticker}-{kind}-{self._next_cid_seq:04d}"

    # ---- inspection ----

    @property
    def open_position(self) -> _OpenPosition | None:
        return self._position

    @property
    def decision_count(self) -> int:
        return self._decisions

    @property
    def skip_count(self) -> int:
        return self._skips

    @property
    def attempted_entry(self) -> bool:
        return self._attempted_entry
