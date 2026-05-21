"""B-prefix alpha-source gate.

Encodes the refined trading-layer guards from the Day 8 operator
validation run (`docs/HANDOFF.md`). The pure-function gate takes the
tick-state inputs and returns either an entry decision or None.

The gate is intentionally not a `Strategy` class — it's a primitive
that both the backtest replay (`sweep_b_prefix.py`) and the live
wrapper can call. Keeping the alpha logic isolated from the harness
means the same code path is exercised in backtest and live.

Refined guards (per the anomaly investigation, commit bd0b6ab):
  1. |edge_cents| >= min_edge (default 5c).
  2. Time-to-close in EITHER 5-10 min OR 30-60 min. Skip 10-30 min
     (mean-reversion regime where the log-normal model fails); skip
     <5 min (stale-quote regime); skip >60 min (out of analyzed scope).
  3. Implied probability in [0.1, 0.5]. Skip very low (<0.1: model
     underpredicts) and high (>0.5: model overshoots).
  4. Best bid + ask both present (None tick is unactionable).
  5. The bid/ask must define a contract we can actually enter:
     BUY YES requires ask < 100; SELL YES requires bid > 0.

A passing gate returns a `GateDecision` with the side, recommended
entry price (ask for BUY, bid for SELL), the original edge, and
implied probability. The caller wraps that into an `EnterLimit` or
a paper-trade log line.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from phantom.strategy.bin_probability import (
    bin_implied_probability,
    edge_cents,
)


@dataclass(frozen=True, slots=True)
class GateConfig:
    """Tunable thresholds for the B-prefix alpha gate.

    Defaults reflect the refined guards from the Day 8 validation
    analysis. Override for sweeps and sensitivity studies.
    """
    min_edge_cents: float = 5.0
    sec_to_close_short_lo: float = 300.0
    sec_to_close_short_hi: float = 600.0
    sec_to_close_long_lo: float = 1800.0
    sec_to_close_long_hi: float = 3600.0
    implied_prob_lo: float = 0.1
    implied_prob_hi: float = 0.5
    # Max yes_ask - yes_bid spread (cents). On illiquid far-from-spot bins
    # the quote can be e.g. bid 5 / ask 95, making the mid (50) meaningless
    # and the executable price terrible — the gate's edge-vs-mid then fires
    # negative-EV trades (Day 8 wall-clock paper finding). Reject bins whose
    # spread exceeds this cap. The backtest's synthesized 2c spreads all
    # pass, so this only removes live illiquid bins the backtest never had.
    max_spread_cents: int = 10
    # Max |edge| (cents). Day 8-9 paper runs found the >=20c-edge cohort
    # lost badly (model overshoot — "too good to be true" quotes are
    # usually a stale/illiquid book, not real alpha). When set, skip
    # entries whose |edge| meets/exceeds this cap. None (default) = no
    # cap, so the live runner — which doesn't set this field — is
    # unchanged.
    max_edge_cents: float | None = None
    # When False, the short (5-10 min) band is dropped entirely and only
    # the long (30-60 min) band is accepted. Day 8-9 paper runs found the
    # short band net-negative. Default True preserves the dual-band
    # behavior (and the live runner's, which doesn't set this field).
    enable_short_band: bool = True
    drift: float = 0.0  # passed through to bin_implied_probability

    def __post_init__(self) -> None:
        if self.min_edge_cents <= 0:
            raise ValueError(
                f"min_edge_cents must be > 0, got {self.min_edge_cents}"
            )
        if self.max_spread_cents < 1:
            raise ValueError(
                f"max_spread_cents must be >= 1, got {self.max_spread_cents}"
            )
        if (
            self.max_edge_cents is not None
            and self.max_edge_cents <= self.min_edge_cents
        ):
            raise ValueError(
                f"max_edge_cents ({self.max_edge_cents}) must be > "
                f"min_edge_cents ({self.min_edge_cents})"
            )
        if not 0.0 <= self.implied_prob_lo <= self.implied_prob_hi <= 1.0:
            raise ValueError(
                f"implied_prob range invalid: "
                f"[{self.implied_prob_lo}, {self.implied_prob_hi}]"
            )
        if self.sec_to_close_short_lo >= self.sec_to_close_short_hi:
            raise ValueError("sec_to_close_short range invalid")
        if self.sec_to_close_long_lo >= self.sec_to_close_long_hi:
            raise ValueError("sec_to_close_long range invalid")
        if self.sec_to_close_short_hi > self.sec_to_close_long_lo:
            raise ValueError(
                "short window must precede long window (no overlap)"
            )


DEFAULT_GATE_CONFIG = GateConfig()


# Skip reason codes — every reason returned from `evaluate_gate` is one
# of these strings. Used for logging + sweep diagnostics (count how
# many ticks fail each gate to spot tuning opportunities).
SKIP_REASONS = (
    "missing_bid_ask",
    "spread_too_wide",
    "edge_too_small",
    "edge_too_large",
    "sec_to_close_below_min",
    "sec_to_close_in_dead_zone",
    "sec_to_close_above_max",
    "implied_too_low",
    "implied_too_high",
    "buy_ask_at_ceiling",
    "sell_bid_at_floor",
    "degenerate_bin",
    "degenerate_market_state",
)


@dataclass(frozen=True, slots=True)
class GateDecision:
    """A passing gate evaluation — caller wraps into an order/log."""
    side: Literal["buy_yes", "sell_yes"]
    entry_price_cents: int
    edge_cents: float
    implied_prob: float
    mid_cents: float
    yes_bid_cents: int
    yes_ask_cents: int


@dataclass(frozen=True, slots=True)
class GateSkip:
    """A failing gate evaluation — records why for diagnostics."""
    reason: str
    edge_cents: float | None = None
    implied_prob: float | None = None
    seconds_to_close: float | None = None


def evaluate_gate(
    *,
    yes_bid_cents: int | None,
    yes_ask_cents: int | None,
    spot_usd: float,
    sigma_annualized: float,
    floor_usd: float,
    cap_usd: float,
    seconds_to_close: float,
    config: GateConfig = DEFAULT_GATE_CONFIG,
) -> GateDecision | GateSkip:
    """Evaluate the B-prefix alpha gate on one tick's inputs.

    Returns either a `GateDecision` (passing) or a `GateSkip` with the
    failure reason (failing). Never returns None — the absence of an
    entry is always paired with a structured reason so the caller can
    count and graph skip causes.

    Inputs:
      - `yes_bid_cents` / `yes_ask_cents`: current orderbook quotes,
        None if unavailable.
      - `spot_usd`: consensus external spot price (mean of Binance +
        Coinbase, or BRTI when banked).
      - `sigma_annualized`: realized vol from the prior N min of
        consensus 1m closes.
      - `floor_usd`, `cap_usd`: the bin's range predicates.
      - `seconds_to_close`: time remaining in the window at this tick.
      - `config`: gate thresholds.
    """
    # Bid/ask must be present for any decision.
    if yes_bid_cents is None or yes_ask_cents is None:
        return GateSkip(reason="missing_bid_ask")

    # Degenerate bin (cap <= floor) → unactionable.
    if cap_usd <= floor_usd:
        return GateSkip(reason="degenerate_bin")
    if spot_usd <= 0 or sigma_annualized <= 0:
        return GateSkip(reason="degenerate_market_state")

    # Spread gate (Day 8 wall-clock finding). An illiquid bin quoted
    # e.g. bid 5 / ask 95 has a meaningless mid (50) and a terrible
    # executable price; the edge-vs-mid would otherwise fire a
    # negative-EV trade. Reject when the spread exceeds the cap.
    if yes_ask_cents - yes_bid_cents > config.max_spread_cents:
        return GateSkip(reason="spread_too_wide")

    # Time-to-close gate. With both bands enabled we trade in EITHER the
    # 5-10 min OR 30-60 min band (skip the 10-30 min mean-reversion zone
    # and the <5 min stale-quote zone). With the short band disabled, only
    # the 30-60 min band is accepted — anything below long_lo is rejected.
    sec = float(seconds_to_close)
    if config.enable_short_band:
        if sec < config.sec_to_close_short_lo:
            return GateSkip(
                reason="sec_to_close_below_min", seconds_to_close=sec,
            )
        if config.sec_to_close_short_hi <= sec < config.sec_to_close_long_lo:
            return GateSkip(
                reason="sec_to_close_in_dead_zone", seconds_to_close=sec,
            )
        if sec > config.sec_to_close_long_hi:
            return GateSkip(
                reason="sec_to_close_above_max", seconds_to_close=sec,
            )
    else:
        if sec < config.sec_to_close_long_lo:
            return GateSkip(
                reason="sec_to_close_below_min", seconds_to_close=sec,
            )
        if sec > config.sec_to_close_long_hi:
            return GateSkip(
                reason="sec_to_close_above_max", seconds_to_close=sec,
            )

    # Compute the model probability + edge.
    implied = bin_implied_probability(
        spot=spot_usd,
        floor=floor_usd,
        cap=cap_usd,
        seconds_to_close=sec,
        annualized_vol=sigma_annualized,
        drift=config.drift,
    )
    mid = (yes_bid_cents + yes_ask_cents) / 2.0
    edge = edge_cents(
        implied_probability=implied,
        orderbook_mid_cents=round(mid),
    )

    # Implied-prob gate (anomaly investigation: model overshoots
    # high-confidence predictions, underpredicts very-low ones).
    if implied < config.implied_prob_lo:
        return GateSkip(
            reason="implied_too_low",
            implied_prob=implied, edge_cents=edge,
            seconds_to_close=sec,
        )
    if implied > config.implied_prob_hi:
        return GateSkip(
            reason="implied_too_high",
            implied_prob=implied, edge_cents=edge,
            seconds_to_close=sec,
        )

    # Edge magnitude gate (sub-5c bands are noise per the calibration).
    if abs(edge) < config.min_edge_cents:
        return GateSkip(
            reason="edge_too_small",
            edge_cents=edge, implied_prob=implied,
            seconds_to_close=sec,
        )

    # Edge magnitude CAP (Day 8-9 paper finding: the >=20c-edge cohort
    # lost badly — extreme model edge usually means a stale/illiquid book,
    # not real alpha). Skip when configured and |edge| meets/exceeds it.
    if config.max_edge_cents is not None and abs(edge) >= config.max_edge_cents:
        return GateSkip(
            reason="edge_too_large",
            edge_cents=edge, implied_prob=implied,
            seconds_to_close=sec,
        )

    # Sign-of-edge determines side. Positive edge = model thinks
    # market underprices YES = BUY YES at the ask. Negative edge =
    # model thinks market overprices YES = SELL YES at the bid.
    if edge > 0:
        if yes_ask_cents >= 100:
            return GateSkip(
                reason="buy_ask_at_ceiling",
                edge_cents=edge, implied_prob=implied,
            )
        return GateDecision(
            side="buy_yes",
            entry_price_cents=yes_ask_cents,
            edge_cents=edge,
            implied_prob=implied,
            mid_cents=mid,
            yes_bid_cents=yes_bid_cents,
            yes_ask_cents=yes_ask_cents,
        )
    # edge < 0 (== 0 already caught by min_edge_cents > 0 gate)
    if yes_bid_cents <= 0:
        return GateSkip(
            reason="sell_bid_at_floor",
            edge_cents=edge, implied_prob=implied,
        )
    return GateDecision(
        side="sell_yes",
        entry_price_cents=yes_bid_cents,
        edge_cents=edge,
        implied_prob=implied,
        mid_cents=mid,
        yes_bid_cents=yes_bid_cents,
        yes_ask_cents=yes_ask_cents,
    )
