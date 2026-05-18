"""Tests for Pool._classify — the synchronous filter chain.

These tests exercise the classification logic without spinning up the
asyncio drain or reaper loops.
"""
from __future__ import annotations

import pytest

from phantom.kalshi.pool import (
    AcceptedTick,
    ManagedConnection,
    Pool,
    PoolConfig,
    Rejected,
    RejectionReason,
)
from tests.fixtures.fake_ws import FakeWS
from tests.fixtures.ws_streams import (
    kalshi_orderbook_delta,
    kalshi_orderbook_snapshot,
    kalshi_subscribed_ack,
)


def _make_pool(**config_kwargs) -> Pool:
    config = PoolConfig(**({"n_connections": 5, **config_kwargs}))
    return Pool(
        config=config,
        markets=["KXBTC-X"],
        connection_factory=lambda cid: lambda: FakeWS([]),
    )


def _register_conn(pool: Pool, conn_id: str = "c1") -> ManagedConnection:
    conn = ManagedConnection(
        conn_id, ["KXBTC-X"], lambda: FakeWS([]), clock=pool.config.clock,
    )
    pool.add_connection(conn)
    return conn


# -------------------- unknown / non-tick frames --------------------

def test_classify_unknown_conn_returns_none() -> None:
    pool = _make_pool()
    frame = kalshi_orderbook_delta("ghost", 0.0, "KXBTC-X", yes_bid=50, yes_ask=51, seq=1)
    assert pool._classify(frame) is None


def test_classify_non_tick_frame_returns_none() -> None:
    pool = _make_pool()
    _register_conn(pool, "c1")
    ack = kalshi_subscribed_ack("c1", 0.0)
    assert pool._classify(ack) is None


# -------------------- L4 first-tick skip --------------------

def test_classify_first_tick_rejected_with_first_tick_reason() -> None:
    pool = _make_pool()
    _register_conn(pool, "c1")
    frame = kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X")
    out = pool._classify(frame)
    assert isinstance(out, Rejected)
    assert out.reason == RejectionReason.FIRST_TICK


def test_classify_second_tick_accepts() -> None:
    pool = _make_pool()
    _register_conn(pool, "c1")
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    out = pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=50, yes_ask=51, seq=2)
    )
    assert isinstance(out, AcceptedTick)
    assert out.market_ticker == "KXBTC-X"
    assert out.sequence == 2


# -------------------- L3 stale guard --------------------

def test_classify_within_baseline_tolerance_accepts() -> None:
    pool = _make_pool(stale_max_delta_cents=10)
    _register_conn(pool, "c1")
    pool.set_baselines({"KXBTC-X": 50})
    # Consume the first tick so L4 doesn't reject our test frame.
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    out = pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=55, yes_ask=56, seq=2)
    )
    assert isinstance(out, AcceptedTick)


def test_classify_outside_baseline_tolerance_rejects_stale() -> None:
    pool = _make_pool(stale_max_delta_cents=5)
    _register_conn(pool, "c1")
    pool.set_baselines({"KXBTC-X": 50})
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    out = pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=80, yes_ask=81, seq=2)
    )
    assert isinstance(out, Rejected)
    assert out.reason == RejectionReason.STALE


def test_classify_no_baseline_skips_stale_guard() -> None:
    """A market without a baseline must still flow through to dedupe + accept."""
    pool = _make_pool(stale_max_delta_cents=1)
    _register_conn(pool, "c1")
    # No baselines set.
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    out = pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=99, yes_ask=99, seq=2)
    )
    assert isinstance(out, AcceptedTick)


# -------------------- L2 dedupe --------------------

def test_classify_duplicate_seq_from_same_market_rejected() -> None:
    pool = _make_pool()
    _register_conn(pool, "c1")
    _register_conn(pool, "c2")
    # Consume first ticks on both connections (L4).
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    pool._classify(kalshi_orderbook_snapshot("c2", 0.0, "KXBTC-X", seq=1))
    # c1 sends seq=5 first, gets accepted; c2 sends same seq=5, rejected.
    out1 = pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=50, yes_ask=51, seq=5)
    )
    out2 = pool._classify(
        kalshi_orderbook_delta("c2", 0.2, "KXBTC-X", yes_bid=50, yes_ask=51, seq=5)
    )
    assert isinstance(out1, AcceptedTick)
    assert isinstance(out2, Rejected)
    assert out2.reason == RejectionReason.DUPLICATE


def test_classify_same_seq_different_market_both_accept() -> None:
    """Kalshi seq is per-market; (A, 5) and (B, 5) are independent."""
    pool = Pool(
        config=PoolConfig(),
        markets=["A", "B"],
        connection_factory=lambda cid: lambda: FakeWS([]),
    )
    _register_conn(pool, "c1")
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "A", seq=1))
    out_a = pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "A", yes_bid=50, yes_ask=51, seq=5)
    )
    out_b = pool._classify(
        kalshi_orderbook_delta("c1", 0.2, "B", yes_bid=50, yes_ask=51, seq=5)
    )
    assert isinstance(out_a, AcceptedTick)
    assert isinstance(out_b, AcceptedTick)


def test_classify_missing_sequence_returns_none_not_accept() -> None:
    """If a tick has no `seq`, we can't dedupe; drop silently rather than risk a double-accept."""
    pool = _make_pool()
    _register_conn(pool, "c1")
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    frame_no_seq = kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=50, yes_ask=51, seq=2)
    # Surgically remove seq from the payload.
    frame_no_seq.payload["msg"]["seq"] = None
    out = pool._classify(frame_no_seq)
    assert out is None


# -------------------- counters and state updates --------------------

def test_classify_increments_per_reason_counters() -> None:
    pool = _make_pool()
    conn = _register_conn(pool, "c1")
    # First tick → FIRST_TICK rejection.
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    metrics = pool.metrics
    assert metrics.rejected_by_reason[RejectionReason.FIRST_TICK] == 1
    assert conn.state.rejected_count == 1
    assert metrics.accepted == 0


def test_classify_accepted_count_tracks_per_conn_and_global() -> None:
    pool = _make_pool()
    conn = _register_conn(pool, "c1")
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=50, yes_ask=51, seq=2)
    )
    pool._classify(
        kalshi_orderbook_delta("c1", 0.2, "KXBTC-X", yes_bid=50, yes_ask=51, seq=3)
    )
    assert pool.metrics.accepted == 2
    assert conn.state.accepted_count == 2


def test_classify_dedupe_size_reflects_acceptances() -> None:
    pool = _make_pool()
    _register_conn(pool, "c1")
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
    pool._classify(
        kalshi_orderbook_delta("c1", 0.1, "KXBTC-X", yes_bid=50, yes_ask=51, seq=2)
    )
    pool._classify(
        kalshi_orderbook_delta("c1", 0.2, "KXBTC-X", yes_bid=50, yes_ask=51, seq=3)
    )
    assert pool.metrics.dedupe_size == 2  # two accepted, one first-tick-skipped


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("first", RejectionReason.FIRST_TICK),
        ("stale", RejectionReason.STALE),
    ],
)
def test_classify_rejected_record_carries_through(
    kind: str, reason: RejectionReason
) -> None:
    pool = _make_pool(stale_max_delta_cents=5)
    _register_conn(pool, "c1")
    if kind == "stale":
        pool.set_baselines({"KXBTC-X": 50})
        # Burn the first-tick slot, then send a stale one.
        pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))
        frame = kalshi_orderbook_delta(
            "c1", 0.1, "KXBTC-X", yes_bid=99, yes_ask=99, seq=2,
        )
    else:
        frame = kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1)
    out = pool._classify(frame)
    assert isinstance(out, Rejected)
    assert out.reason == reason
    assert out.conn_id == "c1"


# -------------------- Sprint 1 backlog: received_at_ms on AcceptedTick --------------------

def test_classify_propagates_received_at_ms_from_frame() -> None:
    """The pool must carry Frame.received_at_ms through to AcceptedTick verbatim.

    Without explicit propagation, AcceptedTick would re-fire the
    default_factory and yield a slightly later timestamp than the
    Frame's — that drift would corrupt downstream wall-clock
    correlation in the recorder and adapter.
    """
    from phantom.kalshi.pool.frame import Frame

    pool = _make_pool()
    _register_conn(pool, "c1")

    # Burn the L4 first-tick slot so the next frame can be accepted.
    pool._classify(kalshi_orderbook_snapshot("c1", 0.0, "KXBTC-X", seq=1))

    pinned_ms = 1_715_702_400_500  # arbitrary fixed epoch ms
    frame = Frame(
        conn_id="c1",
        received_at=0.1,
        payload={
            "type": "orderbook_delta",
            "msg": {"market_ticker": "KXBTC-X", "seq": 2, "yes_bid": 50, "yes_ask": 51},
        },
        received_at_ms=pinned_ms,
    )
    out = pool._classify(frame)
    assert isinstance(out, AcceptedTick)
    assert out.received_at_ms == pinned_ms


def test_frame_sequence_prod_schema_top_level() -> None:
    """Kalshi prod WS puts `seq` at the top of payload alongside `type`.

    Pool's L2 dedupe needs (market_ticker, sequence). If sequence
    parsing fails for the prod schema, every tick post-snapshot gets
    silently dropped — the bug behind Step A v1.1's 0-accepted-tick
    result on 2026-05-18. Probe captured the schema directly:

        {"type": "orderbook_delta", "sid": 1, "seq": 2,
         "msg": {"market_ticker": "...", ...}}
    """
    from phantom.kalshi.pool.frame import Frame
    frame = Frame(
        conn_id="c", received_at=0.0,
        payload={
            "type": "orderbook_delta", "sid": 1, "seq": 7,
            "msg": {"market_ticker": "KXBTC15M-X"},
        },
    )
    assert frame.sequence == 7
    assert frame.market_ticker == "KXBTC15M-X"


def test_frame_sequence_legacy_schema_inside_msg() -> None:
    """Backward compat: older fixtures + demo schema nest seq inside msg.

    The Sprint 1 ws_streams fixtures (kalshi_orderbook_snapshot/delta)
    use this shape; we keep the fallback so 8+ months of existing tests
    don't regress.
    """
    from phantom.kalshi.pool.frame import Frame
    frame = Frame(
        conn_id="c", received_at=0.0,
        payload={
            "type": "orderbook_delta",
            "msg": {"market_ticker": "X", "seq": 11},
        },
    )
    assert frame.sequence == 11


def test_frame_sequence_top_level_wins_over_msg() -> None:
    """When both locations have seq (unusual), the top-level value wins.

    Prevents an off-by-one if Kalshi ever ships an asymmetric schema
    during rotation. Production schema is the authoritative source.
    """
    from phantom.kalshi.pool.frame import Frame
    frame = Frame(
        conn_id="c", received_at=0.0,
        payload={
            "type": "orderbook_delta", "seq": 99,
            "msg": {"market_ticker": "X", "seq": 1},
        },
    )
    assert frame.sequence == 99


def test_frame_sequence_returns_none_when_missing_both_locations() -> None:
    from phantom.kalshi.pool.frame import Frame
    frame = Frame(
        conn_id="c", received_at=0.0,
        payload={"type": "orderbook_delta", "msg": {"market_ticker": "X"}},
    )
    assert frame.sequence is None


def test_frame_and_accepted_tick_default_received_at_ms_to_current_wallclock() -> None:
    """When the field isn't set, default_factory captures epoch ms at construction.

    Bounded check: the captured value must fall between time.time()-before
    and time.time()-after the dataclass constructor runs. This validates
    the field's default actually works without forcing a specific value.
    """
    import time

    from phantom.kalshi.pool.frame import Frame

    before_ms = int(time.time() * 1000)
    frame = Frame(conn_id="c", received_at=0.0, payload={})
    after_ms = int(time.time() * 1000)
    assert before_ms <= frame.received_at_ms <= after_ms

    before_ms = int(time.time() * 1000)
    tick = AcceptedTick(
        conn_id="c", received_at=0.0, market_ticker="X", sequence=1, payload={},
    )
    after_ms = int(time.time() * 1000)
    assert before_ms <= tick.received_at_ms <= after_ms
