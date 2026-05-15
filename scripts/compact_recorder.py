"""Compact ParquetRecorder output partitions.

Sprint 1 backlog item — offline compaction. Walks the recorder's
hive-partitioned output (`date=*/market=*/`) and merges each
partition's `part-*.parquet` files into a single `compact-*.parquet`,
removing the source parts after a successful write.

Usage:
    uv run python scripts/compact_recorder.py data/pool-recordings
    uv run python scripts/compact_recorder.py data/pool-recordings --dry-run

Atomicity: each compacted file is written as `compact-N.parquet.tmp`
and renamed only after the merge succeeds. If the write fails mid-way,
the temp file is removed and the source `part-*.parquet` files stay
intact for retry.

The recorder hot path is untouched — this script is the entire
compaction surface. Run it on whatever cadence makes sense for your
volume (e.g., once a day after market close).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from phantom.kalshi.pool.recorder import compact_recorder_output
from phantom.logging import configure_logging, get_logger

log = get_logger(__name__)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "root",
        type=Path,
        help="Recorder output root (e.g., data/pool-recordings)",
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        help="Logging level (default: INFO)",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    configure_logging(level=args.log_level)

    if not args.root.is_dir():
        log.error("compact_root_not_a_directory", root=str(args.root))
        print(f"Error: {args.root} is not a directory", file=sys.stderr)
        return 2

    summary = compact_recorder_output(args.root)

    print(
        f"Compaction summary for {args.root}:\n"
        f"  partitions seen:       {summary['partitions_seen']}\n"
        f"  partitions compacted:  {summary['partitions_compacted']}\n"
        f"  source files merged:   {summary['files_in']}\n"
        f"  output files written:  {summary['files_out']}\n"
        f"  rows total:            {summary['rows_total']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
