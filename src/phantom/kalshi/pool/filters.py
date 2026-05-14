"""Per-frame and per-window filters for the WS pool.

`first_tick_skip` mutates `ConnectionState.first_tick_seen`; all other
side-effects are scoped to the function's local frame inspection. The
"pure" parts are the L1 evaluation (no state) and the dispatch on Frame
shape — Connection-scoped state lives in `ConnectionState`.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from phantom.kalshi.pool.conn import ConnectionState
from phantom.kalshi.pool.frame import Frame, Rejected, RejectionReason


def first_tick_skip(frame: Frame, state: ConnectionState) -> Frame | Rejected:
    """L4: drop the very first tick from any new connection.

    Kalshi's `orderbook_snapshot` on subscribe is often a cached server-side
    view that's already stale by the time it reaches us. Subsequent
    `orderbook_delta` frames are live. We drop the first tick-shaped frame
    per connection regardless of which type Kalshi sends first.

    Non-tick frames (subscribe-ack, error, ping) pass through unconditionally
    and do not consume the first-tick slot.

    Side effect: sets `state.first_tick_seen = True` on the first tick.
    """
    if not frame.is_tick:
        return frame
    if not state.first_tick_seen:
        state.first_tick_seen = True
        return Rejected(
            conn_id=frame.conn_id,
            received_at=frame.received_at,
            reason=RejectionReason.FIRST_TICK,
            detail=f"type={frame.frame_type}",
        )
    return frame


def stale_tick_guard(
    frame: Frame,
    baseline_cents: int,
    *,
    max_delta_cents: int,
) -> Frame | Rejected:
    """L3: reject ticks whose mid drifts more than `max_delta_cents` from baseline.

    Baselines are POOL-WIDE per market (typically established by L1 warmup,
    one value per market shared across all connections). A slow connection
    must not compare ticks to its own laggy view — that defeats the purpose
    of the consensus baseline.

    Non-tick frames pass through unconditionally. Frames with no observable
    mid (yes_bid/yes_ask missing or non-numeric) pass through because we
    cannot evaluate them — downstream filters or dedupe handle these.

    The comparison is symmetric: a tick at `baseline - max_delta - 1` is
    rejected just as a tick at `baseline + max_delta + 1` is. A tick whose
    delta equals `max_delta_cents` exactly is accepted (inclusive bound).

    Pure function — no state, no I/O. The caller (Pool) supplies the
    baseline for this frame's market.
    """
    if not frame.is_tick:
        return frame
    mid = frame.mid_price_cents
    if mid is None:
        return frame
    delta = abs(mid - baseline_cents)
    if delta > max_delta_cents:
        return Rejected(
            conn_id=frame.conn_id,
            received_at=frame.received_at,
            reason=RejectionReason.STALE,
            detail=f"delta={delta}c baseline={baseline_cents}c max={max_delta_cents}c",
        )
    return frame


@dataclass(frozen=True, slots=True)
class WarmupResult:
    """Outcome of the L1 warmup quality gate for a trading window.

    `per_market_max_jump_cents` is `max(observed_mids) - min(observed_mids)`
    over the gate window (i.e., the total range, not the largest
    consecutive-frame delta). This matches the playbook intent of "did the
    feed stay stable" rather than "did individual ticks bounce by a lot".
    """
    passed: bool
    per_market_tick_counts: dict[str, int]
    per_market_max_jump_cents: dict[str, int]
    reason: str

    @property
    def failed(self) -> bool:
        return not self.passed


def evaluate_warmup_gate(
    frames: Sequence[Frame],
    markets: Sequence[str],
    *,
    min_ticks_per_market: int,
    max_jump_cents: int,
) -> WarmupResult:
    """L1: evaluate whether the warmup window had sufficient quality.

    Pure: takes the frames collected during the gate window and the markets
    being warmed up. Returns a result describing pass/fail and why.

    Pass conditions (all must hold for every market in `markets`):
      - tick count >= min_ticks_per_market
      - at least one frame had an observable mid-price (yes_bid + yes_ask)
      - max(mids) - min(mids) <= max_jump_cents (total range across window)

    Non-tick frames (subscribe-ack, ping, error) are ignored entirely. A
    market that produces only frames with unparseable mids (None) FAILS the
    gate — a feed sending tick-shaped frames with no price signal is
    suspicious and the playbook would skip that window.

    `frames` is consumed single-pass; pass a list or tuple, not a generator
    you intend to reuse.
    """
    target_markets = list(markets)
    counts: dict[str, int] = {m: 0 for m in target_markets}
    observed_mids: dict[str, list[int]] = {m: [] for m in target_markets}

    for frame in frames:
        if not frame.is_tick:
            continue
        m = frame.market_ticker
        if m is None or m not in counts:
            continue
        counts[m] += 1
        mid = frame.mid_price_cents
        if mid is not None:
            observed_mids[m].append(mid)

    max_jumps: dict[str, int] = {}
    failing: list[str] = []
    for m in target_markets:
        c = counts[m]
        mids = observed_mids[m]
        if c < min_ticks_per_market:
            max_jumps[m] = 0
            failing.append(f"{m}: only {c} ticks (need {min_ticks_per_market})")
            continue
        if not mids:
            max_jumps[m] = 0
            failing.append(f"{m}: 0 observable mids in {c} ticks")
            continue
        rng = max(mids) - min(mids)
        max_jumps[m] = rng
        if rng > max_jump_cents:
            failing.append(f"{m}: range {rng}c exceeds limit {max_jump_cents}c")

    if failing:
        return WarmupResult(
            passed=False,
            per_market_tick_counts=counts,
            per_market_max_jump_cents=max_jumps,
            reason="; ".join(failing),
        )
    return WarmupResult(
        passed=True,
        per_market_tick_counts=counts,
        per_market_max_jump_cents=max_jumps,
        reason="ok",
    )
