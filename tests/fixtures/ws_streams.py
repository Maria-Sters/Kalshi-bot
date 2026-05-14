"""Synthetic WebSocket frame generators for pool tests.

Each generator produces dicts shaped like Kalshi WS payloads, suitable for
wrapping in `phantom.kalshi.pool.frame.Frame`. Time-based behavior uses an
injected clock so tests stay deterministic.
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from phantom.kalshi.pool.frame import Frame


def kalshi_subscribed_ack(conn_id: str, received_at: float, sub_id: int = 1) -> Frame:
    """A `subscribed` acknowledgement frame — non-tick."""
    return Frame(
        conn_id=conn_id,
        received_at=received_at,
        payload={"type": "subscribed", "id": sub_id},
    )


def kalshi_orderbook_snapshot(
    conn_id: str,
    received_at: float,
    market_ticker: str,
    *,
    yes_bid: int | None = 50,
    yes_ask: int | None = 51,
    seq: int = 1,
) -> Frame:
    """An `orderbook_snapshot` frame — a tick with the cached server view."""
    return Frame(
        conn_id=conn_id,
        received_at=received_at,
        payload={
            "type": "orderbook_snapshot",
            "msg": {
                "market_ticker": market_ticker,
                "seq": seq,
                "yes_bid": yes_bid,
                "yes_ask": yes_ask,
            },
        },
    )


def kalshi_orderbook_delta(
    conn_id: str,
    received_at: float,
    market_ticker: str,
    *,
    yes_bid: int | None,
    yes_ask: int | None,
    seq: int,
) -> Frame:
    """An `orderbook_delta` frame — the live tick stream."""
    return Frame(
        conn_id=conn_id,
        received_at=received_at,
        payload={
            "type": "orderbook_delta",
            "msg": {
                "market_ticker": market_ticker,
                "seq": seq,
                "yes_bid": yes_bid,
                "yes_ask": yes_ask,
            },
        },
    )


def steady_stream(
    conn_id: str,
    market_ticker: str,
    *,
    start_time: float = 0.0,
    interval_s: float = 0.5,
    n: int = 10,
    start_mid_cents: int = 50,
    drift_cents_per_tick: int = 0,
    start_seq: int = 1,
) -> Iterator[Frame]:
    """N frames at fixed interval, with linear mid drift.

    The first frame is always an `orderbook_snapshot`; subsequent frames are
    `orderbook_delta`. This matches Kalshi's actual subscribe-then-stream
    behavior.
    """
    for i in range(n):
        mid = start_mid_cents + drift_cents_per_tick * i
        bid = mid
        ask = mid + 1
        t = start_time + i * interval_s
        if i == 0:
            yield kalshi_orderbook_snapshot(
                conn_id, t, market_ticker, yes_bid=bid, yes_ask=ask, seq=start_seq + i
            )
        else:
            yield kalshi_orderbook_delta(
                conn_id, t, market_ticker, yes_bid=bid, yes_ask=ask, seq=start_seq + i
            )


def burst_with_jump(
    conn_id: str,
    market_ticker: str,
    *,
    start_time: float = 0.0,
    interval_s: float = 0.1,
    n: int = 5,
    base_mid_cents: int = 50,
    jump_cents: int = 20,
    jump_at_index: int = 2,
) -> Iterator[Frame]:
    """A short stream with a single large mid jump at `jump_at_index`."""
    for i in range(n):
        mid = base_mid_cents + (jump_cents if i >= jump_at_index else 0)
        bid = mid
        ask = mid + 1
        t = start_time + i * interval_s
        if i == 0:
            yield kalshi_orderbook_snapshot(
                conn_id, t, market_ticker, yes_bid=bid, yes_ask=ask, seq=i + 1
            )
        else:
            yield kalshi_orderbook_delta(
                conn_id, t, market_ticker, yes_bid=bid, yes_ask=ask, seq=i + 1
            )


def mixed_markets(
    conn_id: str,
    markets: list[str],
    *,
    n_per_market: int = 5,
    interval_s: float = 0.1,
    start_time: float = 0.0,
) -> Iterator[Frame]:
    """Interleaved frames across multiple markets, round-robin."""
    seqs = dict.fromkeys(markets, 1)
    for i in range(n_per_market * len(markets)):
        market = markets[i % len(markets)]
        t = start_time + i * interval_s
        is_first_for_market = seqs[market] == 1
        if is_first_for_market:
            yield kalshi_orderbook_snapshot(
                conn_id, t, market, yes_bid=50, yes_ask=51, seq=seqs[market]
            )
        else:
            yield kalshi_orderbook_delta(
                conn_id, t, market, yes_bid=50, yes_ask=51, seq=seqs[market]
            )
        seqs[market] += 1


def non_tick_noise(conn_id: str, start_time: float = 0.0) -> Iterator[Frame]:
    """A few non-tick frames: subscribe-ack, ok, ping."""
    yield kalshi_subscribed_ack(conn_id, start_time)
    yield Frame(conn_id=conn_id, received_at=start_time + 0.01, payload={"type": "ok"})
    yield Frame(conn_id=conn_id, received_at=start_time + 0.02, payload={"type": "pong"})


def custom_payload(
    conn_id: str, received_at: float, payload: dict[str, Any]
) -> Frame:
    """Escape hatch for one-off payload shapes."""
    return Frame(conn_id=conn_id, received_at=received_at, payload=payload)
