"""Live BRTI tick smoke - collect N seconds of BRTI ticks and print a summary.

Sprint 5 Day 7 Task 2 closing artifact. Verifies the BRTIClient
module (`src/phantom/sources/brti.py`) connects to the CF Benchmarks
public WS, subscribes to the BRTI value stream, and receives 1-Hz
index ticks.

Usage:
    uv run python scripts/probe_brti.py             # 30s default
    uv run python scripts/probe_brti.py --duration 120  # 2-minute pull

Output is a stat line plus the first/last few ticks. Read-only;
no Parquet or DuckDB writes. For continuous capture, write a
`scripts/capture_brti.py` (analogous to `capture_orderbook.py`)
in a follow-up commit once we want to bank ticks for backtest.
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from phantom.logging import configure_logging
from phantom.sources.brti import collect_ticks


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--duration", type=float, default=30.0,
        help="Seconds to collect (default 30)",
    )
    p.add_argument("--log-level", default="INFO")
    return p.parse_args(argv)


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    configure_logging(level=args.log_level)
    print(f"Collecting BRTI ticks for {args.duration:.0f}s...")
    ticks = await collect_ticks(args.duration)
    print(f"\nReceived {len(ticks)} ticks")
    if not ticks:
        print("NO TICKS — auth or subscribe likely failed; check logs above.")
        return 1
    print(f"  first: time_ms={ticks[0].time_ms}  value=${ticks[0].value:,.2f}")
    print(f"  last:  time_ms={ticks[-1].time_ms}  value=${ticks[-1].value:,.2f}")
    span_s = (ticks[-1].time_ms - ticks[0].time_ms) / 1000.0
    if span_s > 0:
        print(f"  span:  {span_s:.1f}s  cadence={len(ticks)/span_s:.2f} ticks/sec")
    values = [t.value for t in ticks]
    print(f"  value range: ${min(values):,.2f} - ${max(values):,.2f}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
