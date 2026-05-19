"""Long-running BRTI tick banker - DuckDB persistence + reconnect.

Sprint 5 Day 8 Task 3 (optional from HANDOFF). Probe_brti.py is the
30-second smoke; this is the going-forward banker. Each tick from the
CF Benchmarks BRTI WebSocket is appended to a local DuckDB at
`data/brti.duckdb` so the eventual ground-truth dataset accumulates
in parallel with our other captures.

Schema:
    brti_ticks (
        time_ms        BIGINT PRIMARY KEY,  -- BRTI's server-side epoch ms
        value          DOUBLE NOT NULL,     -- USD per BTC
        received_at_ms BIGINT NOT NULL      -- wall-clock receive time here
    )

The PK on `time_ms` means re-runs with overlapping windows are safe -
duplicates are silently ignored via INSERT OR IGNORE. Gaps in
`received_at_ms` between consecutive ticks reveal disconnect periods.

Why this matters: Kalshi KXBTC15M markets settle on a 60-second BRTI
average. Once we have a long enough BRTI tick history banked, we can
compute the actual settlement value for any past minute and use it
as the ground-truth resolution for backtest - replacing the
Binance/Coinbase consensus PROXY in kalshi_db's loader. Historical
BRTI from CF Benchmarks itself is paid-only, so going-forward
banking is the cheap path to that dataset.

Behavior:
- Connects with the embedded public BRTI credentials.
- Batches inserts every `--batch-size` ticks (default 30 = ~30s at
  the 1Hz tick cadence) so memory stays bounded and DuckDB sees one
  short transaction every ~30 seconds rather than 1 per tick.
- On WS close, sleeps `--reconnect-delay` and reconnects (the BRTI
  client itself doesn't reconnect - that's the caller's job per its
  docstring). Reconnect count is logged.
- `--duration` caps the total wall-clock run (default 0 = infinite).
- Ctrl-C flushes the pending buffer and exits cleanly.

Usage:
    # Indefinite banking (Ctrl-C to stop):
    uv run python scripts/capture_brti.py

    # 6-hour pilot:
    uv run python scripts/capture_brti.py --duration 21600

    # Custom DB path + smaller batches:
    uv run python scripts/capture_brti.py \\
        --db /tmp/brti_test.duckdb --batch-size 10
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import duckdb

from phantom.logging import configure_logging, get_logger
from phantom.sources.brti import BRTIClient, BRTITick

log = get_logger(__name__)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS brti_ticks (
    time_ms BIGINT PRIMARY KEY,
    value DOUBLE NOT NULL,
    received_at_ms BIGINT NOT NULL
)
"""


def open_db(path: str) -> duckdb.DuckDBPyConnection:
    """Open (or create) the BRTI tick DB and ensure the schema is present."""
    conn = duckdb.connect(path)
    conn.execute(SCHEMA_SQL)
    return conn


def insert_ticks(
    conn: duckdb.DuckDBPyConnection,
    ticks: list[BRTITick],
) -> int:
    """Insert a batch of ticks. Returns the number of newly-inserted rows.

    Uses INSERT OR IGNORE on the time_ms PK so re-running over an
    overlapping window is a no-op for the overlap region. The return
    value is the actual row count change (handy for diagnostics that
    distinguish "tick received" from "tick newly persisted").
    """
    if not ticks:
        return 0
    before = conn.execute("SELECT COUNT(*) FROM brti_ticks").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO brti_ticks VALUES (?, ?, ?)",
        [(t.time_ms, t.value, t.received_at_ms) for t in ticks],
    )
    after = conn.execute("SELECT COUNT(*) FROM brti_ticks").fetchone()[0]
    return after - before


async def _run_one_session(
    conn: duckdb.DuckDBPyConnection,
    batch_size: int,
    deadline: float | None,
    counters: dict[str, int],
) -> None:
    """Run a single WS session: connect, subscribe, bank until close or deadline.

    Returns normally on a deadline reached (the caller stops). Raises
    on WS close (caller decides whether to reconnect).

    The partial buffer is flushed in a `finally` block so a mid-stream
    disconnect doesn't lose the ticks we already received but hadn't
    yet batched - those are persisted before the exception propagates.
    """
    buffer: list[BRTITick] = []
    try:
        async with BRTIClient() as client:
            async for tick in client.subscribe():
                buffer.append(tick)
                counters["received"] += 1
                if len(buffer) >= batch_size:
                    inserted = insert_ticks(conn, buffer)
                    counters["inserted"] += inserted
                    buffer.clear()
                if deadline is not None and time.time() >= deadline:
                    break
    finally:
        if buffer:
            inserted = insert_ticks(conn, buffer)
            counters["inserted"] += inserted


async def capture_loop(
    conn: duckdb.DuckDBPyConnection,
    *,
    duration_s: float = 0.0,
    batch_size: int = 30,
    reconnect_delay_s: float = 5.0,
) -> dict[str, int]:
    """Capture loop: reconnects on WS failure until duration elapses.

    `duration_s=0` means run indefinitely (until Ctrl-C). The
    `received` counter is "how many ticks did we see" and `inserted`
    is "how many were new in the DB" — useful when overlapping runs
    skip duplicates.
    """
    counters = {"received": 0, "inserted": 0, "reconnects": 0}
    deadline = time.time() + duration_s if duration_s > 0 else None

    while True:
        try:
            await _run_one_session(conn, batch_size, deadline, counters)
            # If we got here without exception, deadline was reached.
            return counters
        except RuntimeError as exc:
            log.warning("brti_session_ended", reason=str(exc))
        except OSError as exc:
            log.warning("brti_socket_error", error=str(exc))

        if deadline is not None and time.time() >= deadline:
            return counters
        counters["reconnects"] += 1
        log.info(
            "brti_reconnecting",
            reconnect_attempt=counters["reconnects"],
            delay_s=reconnect_delay_s,
        )
        await asyncio.sleep(reconnect_delay_s)
        if deadline is not None and time.time() >= deadline:
            return counters


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--db", type=Path, default=Path("data/brti.duckdb"),
        help="DuckDB path (default data/brti.duckdb).",
    )
    p.add_argument(
        "--duration", type=float, default=0.0,
        help="Wall-clock seconds to run (default 0 = infinite, Ctrl-C to stop).",
    )
    p.add_argument(
        "--batch-size", type=int, default=30,
        help="Ticks per batched insert (default 30 ~= one flush every 30s).",
    )
    p.add_argument(
        "--reconnect-delay", type=float, default=5.0,
        help="Seconds to wait before reconnecting after a WS failure.",
    )
    p.add_argument("--log-level", default="INFO")
    return p.parse_args(argv)


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    configure_logging(level=args.log_level)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(str(args.db))
    if args.duration > 0:
        print(
            f"Capturing BRTI ticks for {args.duration:.0f}s to {args.db}",
            flush=True,
        )
    else:
        print(
            f"Capturing BRTI ticks indefinitely to {args.db} (Ctrl-C to stop)",
            flush=True,
        )
    start = time.time()
    try:
        counters = await capture_loop(
            conn,
            duration_s=args.duration,
            batch_size=args.batch_size,
            reconnect_delay_s=args.reconnect_delay,
        )
    finally:
        conn.close()
    elapsed = time.time() - start
    total_rows = duckdb.connect(str(args.db), read_only=True).execute(
        "SELECT COUNT(*) FROM brti_ticks"
    ).fetchone()[0]
    print()
    print(f"Done. Elapsed: {elapsed:.1f}s")
    print(f"  ticks received this run: {counters['received']}")
    print(f"  ticks newly inserted:    {counters['inserted']}")
    print(f"  reconnects:              {counters['reconnects']}")
    print(f"  total rows in DB:        {total_rows}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
