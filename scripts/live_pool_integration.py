"""Day 10 live integration test — Pool + ParquetRecorder + Dashboard on Kalshi demo.

Runs all three production components together against the real Kalshi
demo WebSocket for a configurable duration. Acceptance criteria from
docs/SPRINTS/sprint-1.md §"Acceptance criteria":
  1. Each of the 6 layers has at least one unit test exercising it.        [done in unit tests]
  2. 1-hour live run on demo with zero crashes, zero duplicate accepted
     ticks, jitter reaper culls >=5 connections, respawn budget never
     exceeded.                                                              [this script]
  3. Parquet files for the run readable via pyarrow; row count matches
     live counter.                                                          [verified post-run]
  4. KXBTC backfill produces a DuckDB table with >=1M rows.                [Sprint 2+ goal]
  5. Historical routing test for cutoff-straddling range.                  [in test_historical.py]

Usage:
    uv run python scripts/live_pool_integration.py --duration 60       # 1 minute smoke
    uv run python scripts/live_pool_integration.py --duration 3600     # 1 hour acceptance

The script honors the demo-only gates from scripts/smoke.py: it refuses
to run if env=prod or if any URL doesn't contain "demo".
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from phantom.auth import KalshiSigner
from phantom.clock import check_clock_drift
from phantom.config import Env, Settings, load
from phantom.kalshi.discovery import find_active_btc_market
from phantom.kalshi.pool import (
    ParquetRecorder,
    Pool,
    PoolConfig,
    render_dashboard,
    run_dashboard,
)
from phantom.kalshi.rest import KalshiREST
from phantom.kalshi.ws import KalshiWS
from phantom.logging import configure_logging, get_logger

log = get_logger(__name__)


def _enforce_demo_only(settings: Settings) -> None:
    if settings.env is Env.prod:
        raise SystemExit("REFUSING to run live integration against prod.")
    for url in (settings.rest_base, settings.ws_base):
        if "demo" not in url:
            raise SystemExit(f"REFUSING: URL has no 'demo' marker: {url}")


def _make_factory(ws_url: str, signer: KalshiSigner):
    """Production connection factory.

    Returns `Callable[[conn_id], Callable[[], KalshiWS]]` matching the
    PoolConnectionFactory type. Each new connection mints its own KalshiWS
    instance — the factory pattern Pool requires.
    """
    def factory_for(_conn_id: str):
        def make_ws() -> KalshiWS:
            return KalshiWS(ws_url, signer)
        return make_ws
    return factory_for


async def run_integration(
    *,
    duration_seconds: float,
    n_connections: int,
    output_dir: Path,
    dashboard: bool,
) -> dict:
    """Run Pool + Recorder + (optional) Dashboard for `duration_seconds`.

    Returns a results dict with the final metrics snapshot for the retro.
    """
    settings = load()
    configure_logging(level=settings.log_level)
    _enforce_demo_only(settings)

    drift = await check_clock_drift(settings.rest_base)
    log.info("clock_drift_check_ok", drift_seconds=round(drift, 2))

    signer = KalshiSigner(settings.kalshi_api_key_id, settings.private_key_pem())

    async with KalshiREST(settings.rest_base, signer) as rest:
        ticker = await find_active_btc_market(rest, rank_by="first")
        log.info("integration_ticker_discovered", ticker=ticker)
        print(f"Tracking {ticker}")

    config = PoolConfig(
        n_connections=n_connections,
        # Start respawns more conservative for live test:
        max_respawns_per_minute=10,
        max_respawns_per_cycle=2,
        # Recorder flush frequently so we can see Parquet files appear in real time:
        recorder_flush_rows=500,
        recorder_flush_seconds=10.0,
    )

    pool = Pool(
        config=config,
        markets=[ticker],
        connection_factory=_make_factory(settings.ws_base, signer),
    )
    recorder = ParquetRecorder(
        source=pool.output, output_dir=output_dir, config=config,
    )

    pool_task = asyncio.create_task(pool.run_forever(), name="pool")
    recorder_task = asyncio.create_task(recorder.run_forever(), name="recorder")
    dashboard_task: asyncio.Task | None = None
    if dashboard:
        dashboard_task = asyncio.create_task(run_dashboard(pool), name="dashboard")

    start_at = datetime.now(UTC)
    try:
        await asyncio.sleep(duration_seconds)
    except asyncio.CancelledError:
        log.warning("integration_cancelled_by_signal")
    finally:
        log.info("integration_shutdown_starting")
        for task in (pool_task, recorder_task, dashboard_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(t for t in (pool_task, recorder_task, dashboard_task) if t is not None),
            return_exceptions=True,
        )
        # Final recorder flush before exiting.
        await recorder.aclose()
        # Stop any still-running connections explicitly.
        await pool.stop_all_connections()

    end_at = datetime.now(UTC)
    metrics = pool.metrics
    rejected_summary = {r.value: c for r, c in metrics.rejected_by_reason.items()}
    parquet_files = list(output_dir.rglob("*.parquet"))

    results = {
        "started_at": start_at.isoformat(),
        "ended_at": end_at.isoformat(),
        "duration_seconds": (end_at - start_at).total_seconds(),
        "ticker": ticker,
        "n_connections_configured": n_connections,
        "accepted_ticks": metrics.accepted,
        "live_connections_at_end": metrics.live_connections,
        "dedupe_size": metrics.dedupe_size,
        "dedupe_evictions": metrics.dedupe_evictions,
        "rejected_by_reason": rejected_summary,
        "parquet_files_written": len(parquet_files),
    }

    print("\n" + render_dashboard(metrics, title="Final pool snapshot"))
    print("\nRun summary:")
    print(json.dumps(results, indent=2))
    return results


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--duration", type=float, default=60.0,
                   help="Seconds to run (default 60; use 3600 for the acceptance 1h test)")
    p.add_argument("--connections", type=int, default=3,
                   help="Number of WS connections (default 3; demo is quiet so few are needed)")
    p.add_argument("--output-dir", type=Path, default=Path("data/ticks"),
                   help="Parquet output directory (default data/ticks)")
    p.add_argument("--no-dashboard", action="store_true",
                   help="Disable the live dashboard refresh (useful in scripts)")
    return p.parse_args(argv)


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    await run_integration(
        duration_seconds=args.duration,
        n_connections=args.connections,
        output_dir=args.output_dir,
        dashboard=not args.no_dashboard,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
