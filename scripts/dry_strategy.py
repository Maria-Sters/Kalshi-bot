"""Day 5 mid-sprint check: drive Type 1 through the default scenario suite.

Runs every scenario in `default_btc_suite()` through a freshly-built
`Type1BtcWindowOpen` and prints a markdown-ish report. Exits 0 on 100%
pass, 1 otherwise — useful as a CI gate before Days 6-7 build the
backtest harness on top of the strategy.

Usage:
    uv run python scripts/dry_strategy.py
    uv run python scripts/dry_strategy.py --verbose
"""
from __future__ import annotations

import argparse
import sys

from phantom.strategy import (
    Type1BtcWindowOpen,
    default_btc_suite,
    format_report,
    run_suite,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verbose", action="store_true",
        help="Also print full action tuples per scenario",
    )
    args = parser.parse_args(argv)

    suite = default_btc_suite()
    report = run_suite(suite, strategy_factory=Type1BtcWindowOpen)
    print(format_report(report))

    if args.verbose:
        print("\nFull actions per scenario:")
        for r in report.results:
            print(f"  {r.case.name}")
            for a in r.actions:
                print(f"    {a!r}")

    if report.failed:
        print(f"\n{report.failed} of {report.total} scenarios failed — "
              "fix Type 1 logic before Days 6-7.", file=sys.stderr)
        return 1
    print(f"\nAll {report.total} scenarios passed. Type 1 is ready for Days 6-7.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
