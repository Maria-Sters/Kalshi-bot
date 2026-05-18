"""Tests for scripts/capture_orderbook.py (Sprint 5 Step A).

Covers the pure discovery-action logic, the MarketWorker lifecycle (using
FakeWS), and the end-to-end discovery-step iteration with a mocked REST
client. Does NOT exercise the network-bound `run_capture` entry point;
that requires a live Kalshi connection and is operator-validated.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from phantom.auth import KalshiSigner
from phantom.kalshi.discovery import MarketCandidate
from phantom.kalshi.pool import PoolConfig
from phantom.kalshi.rest import KalshiREST
from tests.fixtures.fake_ws import FakeWS

# Load the script as a module so its top-level functions are importable.
_HERE = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "capture_orderbook", _HERE / "scripts" / "capture_orderbook.py",
)
assert _SPEC is not None and _SPEC.loader is not None
capture_orderbook = importlib.util.module_from_spec(_SPEC)
sys.modules["capture_orderbook"] = capture_orderbook
_SPEC.loader.exec_module(capture_orderbook)


# ---------- fixtures -------------------------------------------------------


@pytest.fixture(scope="module")
def signer() -> KalshiSigner:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return KalshiSigner("kid", pem)


def _make_candidate(
    ticker: str = "KXBTC15M-26MAY180830-50",
    *,
    close_time: str = "2099-12-31T23:59:00Z",
    volume: int = 0,
) -> MarketCandidate:
    return MarketCandidate(
        ticker=ticker,
        status="active",
        volume=volume,
        open_interest=0,
        close_time=close_time,
        floor_strike=50000.0,
    )


def _empty_factory():
    """Factory yielding FakeWS with no frames — used when we just need
    a worker to be constructible without doing real I/O."""
    return lambda _cid: lambda: FakeWS([])


# ---------- _close_time_to_ms ---------------------------------------------


def test_close_time_to_ms_iso_z_suffix() -> None:
    ms = capture_orderbook._close_time_to_ms("2026-05-17T08:30:00Z")
    assert ms == 1779006600000


def test_close_time_to_ms_iso_offset_suffix() -> None:
    ms = capture_orderbook._close_time_to_ms("2026-05-17T08:30:00+00:00")
    assert ms == 1779006600000


def test_close_time_to_ms_empty_returns_none() -> None:
    assert capture_orderbook._close_time_to_ms("") is None


def test_close_time_to_ms_garbage_returns_none() -> None:
    assert capture_orderbook._close_time_to_ms("not a date") is None


# ---------- compute_discovery_actions -------------------------------------


def test_actions_empty_when_no_candidates_and_no_workers() -> None:
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[], active_workers={}, now_ms=1_000_000_000_000,
    )
    assert actions.to_spawn == ()
    assert actions.to_stop == ()


def test_actions_spawn_new_candidate() -> None:
    cand = _make_candidate("K-A", close_time="2099-01-01T00:00:00Z")
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[cand], active_workers={}, now_ms=1_000_000_000_000,
    )
    assert actions.to_spawn == (cand,)
    assert actions.to_stop == ()


def test_actions_no_spawn_if_already_in_workers() -> None:
    cand = _make_candidate("K-A", close_time="2099-01-01T00:00:00Z")
    fake_worker = capture_orderbook.MarketWorker(
        ticker="K-A",
        close_time_ms=9_999_999_999_000,
        pool=None,  # type: ignore[arg-type]
        recorder=None,  # type: ignore[arg-type]
    )
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[cand],
        active_workers={"K-A": fake_worker},
        now_ms=1_000_000_000_000,
    )
    assert actions.to_spawn == ()


def test_actions_no_spawn_if_close_time_already_past() -> None:
    cand = _make_candidate("K-A", close_time="1970-01-01T00:00:00Z")
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[cand], active_workers={}, now_ms=1_000_000_000_000,
    )
    assert actions.to_spawn == ()


def test_actions_no_spawn_if_close_time_unparseable() -> None:
    cand = _make_candidate("K-A", close_time="not a date")
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[cand], active_workers={}, now_ms=1_000_000_000_000,
    )
    assert actions.to_spawn == ()


def test_actions_stop_worker_with_close_time_passed() -> None:
    fake_worker = capture_orderbook.MarketWorker(
        ticker="K-A",
        close_time_ms=500_000_000_000,  # well before now
        pool=None,  # type: ignore[arg-type]
        recorder=None,  # type: ignore[arg-type]
    )
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[],
        active_workers={"K-A": fake_worker},
        now_ms=1_000_000_000_000,
    )
    assert actions.to_stop == ("K-A",)


def test_actions_keep_worker_missing_from_discovery_but_still_active() -> None:
    """Discovery hiccups must not tear down a still-active worker."""
    fake_worker = capture_orderbook.MarketWorker(
        ticker="K-A",
        close_time_ms=9_999_999_999_000,  # well in future
        pool=None,  # type: ignore[arg-type]
        recorder=None,  # type: ignore[arg-type]
    )
    actions = capture_orderbook.compute_discovery_actions(
        candidates=[],  # discovery returned nothing
        active_workers={"K-A": fake_worker},
        now_ms=1_000_000_000_000,
    )
    assert actions.to_stop == ()


def test_actions_stop_dead_worker() -> None:
    """A worker whose tasks have failed is_dead → tear it down."""

    class _DeadWorker:
        ticker = "K-A"
        close_time_ms = 9_999_999_999_000  # still in future

        def is_dead(self) -> bool:
            return True

    actions = capture_orderbook.compute_discovery_actions(
        candidates=[],
        active_workers={"K-A": _DeadWorker()},  # type: ignore[dict-item]
        now_ms=1_000_000_000_000,
    )
    assert actions.to_stop == ("K-A",)


# ---------- build_worker ---------------------------------------------------


def test_build_worker_happy_path(tmp_path: Path) -> None:
    cand = _make_candidate("K-A", close_time="2099-01-01T00:00:00Z")
    worker = capture_orderbook.build_worker(
        cand=cand,
        factory=_empty_factory(),
        output_dir=tmp_path,
        config=PoolConfig(n_connections=1),
    )
    assert worker.ticker == "K-A"
    assert worker.close_time_ms == 4_070_908_800_000
    assert worker.pool is not None
    assert worker.recorder is not None


def test_build_worker_raises_on_unparseable_close_time(tmp_path: Path) -> None:
    cand = _make_candidate("K-A", close_time="not a date")
    with pytest.raises(ValueError, match="unparseable close_time"):
        capture_orderbook.build_worker(
            cand=cand,
            factory=_empty_factory(),
            output_dir=tmp_path,
            config=PoolConfig(n_connections=1),
        )


# ---------- MarketWorker lifecycle ----------------------------------------


def test_market_worker_is_dead_before_start() -> None:
    """A never-started worker is not dead — its tasks are still None."""
    cand = _make_candidate(close_time="2099-01-01T00:00:00Z")
    worker = capture_orderbook.build_worker(
        cand=cand,
        factory=_empty_factory(),
        output_dir=Path("data/_unused"),
        config=PoolConfig(n_connections=1),
    )
    assert worker.is_dead() is False


async def test_market_worker_start_stop_clean(tmp_path: Path) -> None:
    """Lifecycle smoke: start then immediately stop. Recorder flushes."""
    cand = _make_candidate("K-A", close_time="2099-01-01T00:00:00Z")
    worker = capture_orderbook.build_worker(
        cand=cand,
        factory=_empty_factory(),
        output_dir=tmp_path,
        config=PoolConfig(
            n_connections=1, recorder_flush_seconds=0.05, recorder_flush_rows=10,
        ),
    )
    worker.start()
    # Yield to give the tasks a moment to begin draining.
    await asyncio.sleep(0.05)
    await worker.stop()
    # Idempotent — second stop should be a no-op.
    await worker.stop()
    assert worker._pool_task is None  # cleared in stop()
    assert worker._recorder_task is None


async def test_market_worker_stop_idempotent_without_start(tmp_path: Path) -> None:
    cand = _make_candidate(close_time="2099-01-01T00:00:00Z")
    worker = capture_orderbook.build_worker(
        cand=cand,
        factory=_empty_factory(),
        output_dir=tmp_path,
        config=PoolConfig(n_connections=1),
    )
    # Never started — stop should not crash.
    await worker.stop()


async def test_market_worker_start_twice_raises(tmp_path: Path) -> None:
    cand = _make_candidate(close_time="2099-01-01T00:00:00Z")
    worker = capture_orderbook.build_worker(
        cand=cand,
        factory=_empty_factory(),
        output_dir=tmp_path,
        config=PoolConfig(n_connections=1),
    )
    worker.start()
    try:
        with pytest.raises(RuntimeError, match="already started"):
            worker.start()
    finally:
        await worker.stop()


# ---------- run_one_discovery_step ----------------------------------------


def _mock_active_response(markets: list[dict]) -> httpx.MockTransport:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"markets": markets})
    return httpx.MockTransport(handler)


def _market_payload(
    ticker: str,
    *,
    close_time: str = "2099-12-31T23:59:00Z",
    status: str = "active",
) -> dict[str, Any]:
    return {
        "ticker": ticker, "status": status,
        "volume": 1000, "open_interest": 50,
        "close_time": close_time, "floor_strike": 50000.0,
    }


async def test_discovery_step_spawns_new_market(
    tmp_path: Path, signer: KalshiSigner,
) -> None:
    transport = _mock_active_response([_market_payload("K-A")])
    workers: dict[str, capture_orderbook.MarketWorker] = {}
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        actions = await capture_orderbook.run_one_discovery_step(
            rest=rest, series_ticker="KXBTC15M",
            workers=workers, factory=_empty_factory(),
            output_dir=tmp_path,
            config=PoolConfig(n_connections=1),
            now_ms=1_000_000_000_000,
        )
        assert len(actions.to_spawn) == 1
        assert actions.to_spawn[0].ticker == "K-A"
        assert "K-A" in workers
        # Cleanup so the test doesn't leave dangling tasks.
        await capture_orderbook.shutdown_workers(workers)


async def test_discovery_step_no_double_spawn(
    tmp_path: Path, signer: KalshiSigner,
) -> None:
    transport = _mock_active_response([_market_payload("K-A")])
    workers: dict[str, capture_orderbook.MarketWorker] = {}
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        a1 = await capture_orderbook.run_one_discovery_step(
            rest=rest, series_ticker="KXBTC15M",
            workers=workers, factory=_empty_factory(),
            output_dir=tmp_path,
            config=PoolConfig(n_connections=1),
            now_ms=1_000_000_000_000,
        )
        a2 = await capture_orderbook.run_one_discovery_step(
            rest=rest, series_ticker="KXBTC15M",
            workers=workers, factory=_empty_factory(),
            output_dir=tmp_path,
            config=PoolConfig(n_connections=1),
            now_ms=1_000_000_000_000,
        )
        assert len(a1.to_spawn) == 1
        assert len(a2.to_spawn) == 0  # already a worker
        assert len(workers) == 1
        await capture_orderbook.shutdown_workers(workers)


async def test_discovery_step_tears_down_expired_market(
    tmp_path: Path, signer: KalshiSigner,
) -> None:
    """A worker whose close_time has passed gets torn down on next step,
    even if discovery still lists it."""
    transport = _mock_active_response([
        _market_payload("K-A", close_time="2026-05-17T08:30:00Z"),
    ])
    workers: dict[str, capture_orderbook.MarketWorker] = {}
    async with KalshiREST(
        "https://demo-api.kalshi.co/trade-api/v2", signer, transport=transport,
    ) as rest:
        # First step: now is before close_time → spawn.
        a1 = await capture_orderbook.run_one_discovery_step(
            rest=rest, series_ticker="KXBTC15M",
            workers=workers, factory=_empty_factory(),
            output_dir=tmp_path,
            config=PoolConfig(n_connections=1),
            now_ms=1_700_000_000_000,  # well before 2026-05-17
        )
        assert len(a1.to_spawn) == 1

        # Second step: now is well after close_time → tear down.
        a2 = await capture_orderbook.run_one_discovery_step(
            rest=rest, series_ticker="KXBTC15M",
            workers=workers, factory=_empty_factory(),
            output_dir=tmp_path,
            config=PoolConfig(n_connections=1),
            now_ms=2_000_000_000_000,  # well after close_time
        )
        assert "K-A" in a2.to_stop
        assert workers == {}


# ---------- shutdown_workers ----------------------------------------------


async def test_shutdown_workers_drains_dict(tmp_path: Path) -> None:
    cand1 = _make_candidate("K-A", close_time="2099-01-01T00:00:00Z")
    cand2 = _make_candidate("K-B", close_time="2099-01-01T00:00:00Z")
    workers: dict[str, capture_orderbook.MarketWorker] = {}
    for c in (cand1, cand2):
        w = capture_orderbook.build_worker(
            cand=c, factory=_empty_factory(),
            output_dir=tmp_path, config=PoolConfig(n_connections=1),
        )
        w.start()
        workers[c.ticker] = w
    await asyncio.sleep(0.02)
    await capture_orderbook.shutdown_workers(workers)
    assert workers == {}


async def test_shutdown_workers_empty_dict_no_op() -> None:
    workers: dict[str, capture_orderbook.MarketWorker] = {}
    await capture_orderbook.shutdown_workers(workers)
    assert workers == {}


# ---------- pool heartbeat -------------------------------------------------


def test_log_pool_heartbeat_empty_workers_no_op() -> None:
    """No exceptions raised when there are no workers."""
    capture_orderbook.log_pool_heartbeat({})


def test_log_pool_heartbeat_with_workers(tmp_path: Path) -> None:
    """Heartbeat reads metrics from each worker's pool without raising."""
    cand = _make_candidate("K-A", close_time="2099-01-01T00:00:00Z")
    worker = capture_orderbook.build_worker(
        cand=cand,
        factory=_empty_factory(),
        output_dir=tmp_path,
        config=PoolConfig(n_connections=1),
    )
    workers = {"K-A": worker}
    # Should not raise — just emits a structlog INFO line.
    capture_orderbook.log_pool_heartbeat(workers)


# ---------- argparse smoke ------------------------------------------------


def test_parse_args_defaults() -> None:
    args = capture_orderbook._parse_args([])
    assert args.series == "KXBTC15M"
    assert args.output_dir == Path("data/orderbook")
    assert args.discovery_interval == 60.0
    assert args.connections_per_market == 1
    assert args.duration is None


def test_parse_args_overrides() -> None:
    args = capture_orderbook._parse_args([
        "--series", "KXBTC",
        "--output-dir", "data/foo",
        "--discovery-interval", "30",
        "--connections-per-market", "3",
        "--duration", "120",
    ])
    assert args.series == "KXBTC"
    assert args.output_dir == Path("data/foo")
    assert args.discovery_interval == 30.0
    assert args.connections_per_market == 3
    assert args.duration == 120.0
