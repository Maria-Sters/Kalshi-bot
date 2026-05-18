"""Multi-market live orderbook capture for KXBTC15M (Sprint 5 Step A).

Long-lived operator-driven process. Discovers active KXBTC15M markets every
N seconds, spawns a Pool+ParquetRecorder pair per market, tears them down
when the market closes. Writes orderbook_delta frames to data/orderbook/.

Design notes (HANDOFF.md Step A):
- Pool's `markets` list is fixed at construction, so dynamic multi-market
  capture uses a Pool-per-market pattern. Each ticker gets its own Pool +
  ParquetRecorder pair; the recorder writes to data/orderbook/date=Y/
  market=ticker/ so the per-market subdirectories don't collide.
- Discovery loop polls `list_active_markets(series_ticker=...)` every N
  seconds. Spawn condition: ticker is in the discovery result AND not in
  state.workers. Tear-down condition: market's close_time has passed, OR
  the worker's tasks have died (defensive — next cycle re-spawns).
- KXBTC15M opens a new 15-min market every 15 min on a fixed grid, so at
  any moment there are typically 1-2 active windows. With 5 connections
  per market, total concurrent WS subscriptions stay well under any sane
  per-IP limit.
- This script does NOT enforce demo-only. Live orderbook capture against
  prod is the intended use — KXBTC15M has real volume only on prod.
  Operator must set PHANTOM_ENV=prod in .env beforehand.

Usage:
    uv run python scripts/capture_orderbook.py
    uv run python scripts/capture_orderbook.py --duration 21600  # 6h pilot
    uv run python scripts/capture_orderbook.py --series KXBTC15M --connections-per-market 5

Acceptance criteria (HANDOFF.md):
  - 6-hour pilot captures >=4 markets' full lifetimes (open -> close).
  - Per-market trade counts within 5% of /markets/trades for the same window.
  - Orderbook reconstruction at any sampled second yields a non-empty
    (bid_levels, ask_levels) snapshot for >=90% of seconds the market was open.
  - ParquetRecorder writes one file per market per hour, no corruption.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from phantom.auth import KalshiSigner
from phantom.clock import check_clock_drift
from phantom.config import Settings, load
from phantom.kalshi.discovery import MarketCandidate, list_active_markets
from phantom.kalshi.pool import ParquetRecorder, Pool, PoolConfig
from phantom.kalshi.pool.pool import PoolConnectionFactory
from phantom.kalshi.rest import KalshiREST
from phantom.kalshi.ws import KalshiWS
from phantom.logging import configure_logging, get_logger

log = get_logger(__name__)


# ---------- helpers --------------------------------------------------------


def _close_time_to_ms(close_time: str) -> int | None:
    """Parse a Kalshi ISO-8601 close_time string into epoch ms.

    Duplicates `phantom.kalshi.historical._close_time_to_ms` to avoid
    importing a private helper. Both follow the same Kalshi spec.
    """
    if not close_time:
        return None
    s = close_time[:-1] + "+00:00" if close_time.endswith("Z") else close_time
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _make_factory(ws_url: str, signer: KalshiSigner) -> PoolConnectionFactory:
    """Production connection factory. One fresh KalshiWS per connection."""
    def factory_for(_conn_id: str):
        def make_ws() -> KalshiWS:
            return KalshiWS(ws_url, signer)
        return make_ws
    return factory_for


# ---------- discovery action computation (pure, testable) ------------------


@dataclass(frozen=True, slots=True)
class DiscoveryActions:
    """Decisions for one discovery cycle. Pure data — no I/O effects."""

    to_spawn: tuple[MarketCandidate, ...]
    to_stop: tuple[str, ...]


def compute_discovery_actions(
    *,
    candidates: list[MarketCandidate],
    active_workers: dict[str, MarketWorker],
    now_ms: int,
) -> DiscoveryActions:
    """Decide which markets to spawn and which to tear down.

    Spawn rule: candidate ticker is not currently in `active_workers` AND
    its `close_time` has not passed AND its `close_time` parses cleanly.
    Tear-down rule: existing worker's `close_time_ms` is <= now_ms, OR its
    tasks have completed/raised (worker is dead).

    Discovery-absent is intentionally NOT a tear-down signal: if discovery
    hiccups but the market is still active, we don't want to drop the
    worker. close_time is the authoritative end-of-life signal.
    """
    to_spawn: list[MarketCandidate] = []
    for cand in candidates:
        if cand.ticker in active_workers:
            continue
        close_ms = _close_time_to_ms(cand.close_time)
        if close_ms is None or close_ms <= now_ms:
            continue
        to_spawn.append(cand)

    to_stop: list[str] = []
    for ticker, worker in active_workers.items():
        if worker.close_time_ms <= now_ms or worker.is_dead():
            to_stop.append(ticker)

    return DiscoveryActions(
        to_spawn=tuple(to_spawn),
        to_stop=tuple(to_stop),
    )


# ---------- MarketWorker ---------------------------------------------------


@dataclass(slots=True)
class MarketWorker:
    """Pool + ParquetRecorder pair for one ticker, with lifecycle helpers.

    Construction is lightweight; `start()` mints the asyncio tasks that
    actually run the pool + recorder. `stop()` cancels them and runs the
    recorder's final flush.
    """

    ticker: str
    close_time_ms: int
    pool: Pool
    recorder: ParquetRecorder
    _pool_task: asyncio.Task[None] | None = field(default=None, init=False)
    _recorder_task: asyncio.Task[None] | None = field(default=None, init=False)

    def start(self) -> None:
        if self._pool_task is not None:
            raise RuntimeError(f"worker {self.ticker} already started")
        self._pool_task = asyncio.create_task(
            self.pool.run_forever(), name=f"pool-{self.ticker}",
        )
        self._recorder_task = asyncio.create_task(
            self.recorder.run_forever(), name=f"recorder-{self.ticker}",
        )

    def is_dead(self) -> bool:
        """True if the pool or recorder task has finished (success or error)."""
        for t in (self._pool_task, self._recorder_task):
            if t is not None and t.done():
                return True
        return False

    async def stop(self) -> None:
        """Cancel both tasks, final-flush the recorder, stop connections."""
        for t in (self._pool_task, self._recorder_task):
            if t is not None and not t.done():
                t.cancel()
        for t in (self._pool_task, self._recorder_task):
            if t is None:
                continue
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.recorder.aclose()
        await self.pool.stop_all_connections()
        self._pool_task = None
        self._recorder_task = None


def build_worker(
    *,
    cand: MarketCandidate,
    factory: PoolConnectionFactory,
    output_dir: Path,
    config: PoolConfig,
) -> MarketWorker:
    """Construct a MarketWorker (does not start the asyncio tasks)."""
    close_ms = _close_time_to_ms(cand.close_time)
    if close_ms is None:
        raise ValueError(
            f"market {cand.ticker} has unparseable close_time: {cand.close_time!r}"
        )
    pool = Pool(
        config=config,
        markets=[cand.ticker],
        connection_factory=factory,
    )
    recorder = ParquetRecorder(
        source=pool.output,
        output_dir=output_dir,
        config=config,
    )
    return MarketWorker(
        ticker=cand.ticker,
        close_time_ms=close_ms,
        pool=pool,
        recorder=recorder,
    )


# ---------- capture loop ---------------------------------------------------


async def run_one_discovery_step(
    *,
    rest: KalshiREST,
    series_ticker: str,
    workers: dict[str, MarketWorker],
    factory: PoolConnectionFactory,
    output_dir: Path,
    config: PoolConfig,
    now_ms: int | None = None,
) -> DiscoveryActions:
    """One iteration: discover, spawn new workers, tear down stale ones.

    Returns the DiscoveryActions taken — useful for tests and logging.
    """
    candidates = await list_active_markets(rest, series_ticker=series_ticker)
    actions = compute_discovery_actions(
        candidates=candidates,
        active_workers=workers,
        now_ms=now_ms if now_ms is not None else _now_ms(),
    )

    for cand in actions.to_spawn:
        worker = build_worker(
            cand=cand, factory=factory, output_dir=output_dir, config=config,
        )
        worker.start()
        workers[cand.ticker] = worker
        log.info(
            "capture_worker_spawn",
            ticker=cand.ticker,
            close_time=cand.close_time,
            volume=cand.volume,
            open_interest=cand.open_interest,
            n_workers=len(workers),
        )

    for ticker in actions.to_stop:
        worker = workers.pop(ticker, None)
        if worker is None:
            continue
        await worker.stop()
        log.info(
            "capture_worker_stop",
            ticker=ticker,
            n_workers=len(workers),
        )

    if not actions.to_spawn and not actions.to_stop:
        log.debug(
            "capture_discovery_steady",
            n_candidates=len(candidates),
            n_workers=len(workers),
        )

    return actions


async def discovery_loop(
    *,
    rest: KalshiREST,
    series_ticker: str,
    workers: dict[str, MarketWorker],
    factory: PoolConnectionFactory,
    output_dir: Path,
    config: PoolConfig,
    discovery_interval_s: float,
) -> None:
    """Run discovery + spawn/tear-down forever. Cancel to stop."""
    while True:
        try:
            await run_one_discovery_step(
                rest=rest,
                series_ticker=series_ticker,
                workers=workers,
                factory=factory,
                output_dir=output_dir,
                config=config,
            )
            log_pool_heartbeat(workers)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "capture_discovery_error",
                error=type(exc).__name__,
                message=str(exc),
                n_workers=len(workers),
            )
        await asyncio.sleep(discovery_interval_s)


def log_pool_heartbeat(workers: dict[str, MarketWorker]) -> None:
    """One INFO line per discovery cycle showing pool/recorder state.

    Lets the operator see at a glance whether ticks are flowing.
    Without this, a 6-hour pilot looks identical to a 6-hour outage
    in the log (both produce only ws_connected / reaper events).
    """
    for ticker, worker in workers.items():
        try:
            metrics = worker.pool.metrics
            log.info(
                "capture_pool_heartbeat",
                ticker=ticker,
                accepted=metrics.accepted,
                live_conns=metrics.live_connections,
                dedupe_size=metrics.dedupe_size,
                rejected=dict(metrics.rejected_by_reason),
                buffered=worker.recorder.buffered_count,
            )
        except Exception as exc:
            log.warning(
                "capture_pool_heartbeat_error",
                ticker=ticker,
                error=type(exc).__name__,
                message=str(exc),
            )


async def shutdown_workers(workers: dict[str, MarketWorker]) -> None:
    """Tear down every worker in `workers`. Idempotent."""
    for ticker in list(workers):
        worker = workers.pop(ticker)
        try:
            await worker.stop()
        except Exception as exc:
            log.warning(
                "capture_shutdown_error",
                ticker=ticker,
                error=type(exc).__name__,
                message=str(exc),
            )


# ---------- entry point ----------------------------------------------------


async def run_capture(
    *,
    series_ticker: str,
    output_dir: Path,
    discovery_interval_s: float,
    connections_per_market: int,
    duration_s: float | None,
) -> dict:
    """Top-level capture loop. Returns a summary dict at shutdown."""
    settings = load()
    configure_logging(level=settings.log_level)
    log.info(
        "capture_starting",
        series=series_ticker,
        env=settings.env.value,
        rest_base=settings.rest_base,
        ws_base=settings.ws_base,
        output_dir=str(output_dir),
        discovery_interval_s=discovery_interval_s,
        connections_per_market=connections_per_market,
        duration_s=duration_s,
    )

    drift = await check_clock_drift(settings.rest_base)
    log.info("capture_clock_drift_ok", drift_seconds=round(drift, 2))

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())
    factory = _make_factory(settings.ws_base, signer)
    config = PoolConfig(
        n_connections=connections_per_market,
        # Modest respawn budgets for production. Prefer slower respawn over
        # bursty reconnect storms.
        max_respawns_per_minute=10,
        max_respawns_per_cycle=2,
        # Hourly partition rotation comes naturally from the date= partition
        # key in the recorder; flush within partitions every 30s / 5000 rows.
        recorder_flush_rows=5_000,
        recorder_flush_seconds=30.0,
        # Recording-mode reaper tuning: don't kill connections that are
        # actively producing data. Sprint 1's default of grace=8s +
        # cycle=4s was designed for trading-latency optimization (find
        # the fastest of many connections). For 6h+ recording we want
        # connections to stay alive as long as possible. spawn_cycle=120
        # checks every 2 min; jitter_grace=300 means a connection must
        # be alive 5 min before being eligible for culling, by which
        # time it has tens of thousands of frames in the cache.
        spawn_cycle_seconds=120.0,
        jitter_grace_seconds=300.0,
    )
    workers: dict[str, MarketWorker] = {}

    started_at = datetime.now(UTC)

    async with KalshiREST(settings.rest_base, signer) as rest:
        loop_task = asyncio.create_task(
            discovery_loop(
                rest=rest,
                series_ticker=series_ticker,
                workers=workers,
                factory=factory,
                output_dir=output_dir,
                config=config,
                discovery_interval_s=discovery_interval_s,
            ),
            name="capture-discovery",
        )
        try:
            if duration_s is not None:
                await asyncio.sleep(duration_s)
                loop_task.cancel()
            await loop_task
        except asyncio.CancelledError:
            log.warning("capture_cancelled")
        finally:
            log.info("capture_shutdown_start", n_workers=len(workers))
            await shutdown_workers(workers)

    ended_at = datetime.now(UTC)
    summary = {
        "series": series_ticker,
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "duration_seconds": (ended_at - started_at).total_seconds(),
        "output_dir": str(output_dir),
    }
    log.info("capture_done", **summary)
    print(json.dumps(summary, indent=2))
    return summary


# ---------- CLI ------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--series", default="KXBTC15M",
        help="Kalshi series_ticker to subscribe (default KXBTC15M)",
    )
    p.add_argument(
        "--output-dir", type=Path, default=Path("data/orderbook"),
        help="Parquet output directory (default data/orderbook)",
    )
    p.add_argument(
        "--discovery-interval", type=float, default=60.0,
        help="Seconds between active-market discovery polls (default 60)",
    )
    p.add_argument(
        "--connections-per-market", type=int, default=1,
        help=(
            "Pool size per active market (default 1). KXBTC15M emits "
            "~196 frames/sec/market — one connection is plenty. The v0 "
            "default of 5 produced zero accepted ticks against prod "
            "(multi-connection conflict under investigation)."
        ),
    )
    p.add_argument(
        "--duration", type=float, default=None,
        help="Total seconds to run; default None = run until Ctrl+C",
    )
    return p.parse_args(argv)


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    await run_capture(
        series_ticker=args.series,
        output_dir=args.output_dir,
        discovery_interval_s=args.discovery_interval,
        connections_per_market=args.connections_per_market,
        duration_s=args.duration,
    )
    return 0


def _load_settings_for_main() -> Settings:
    """Indirection so tests can patch settings loading if needed."""
    return load()


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
