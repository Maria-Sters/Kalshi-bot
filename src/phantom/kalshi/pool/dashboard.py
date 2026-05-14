"""Text dashboard for the WebSocket pool.

A stopgap until Phase 7's Textual TUI lands. Prints a fixed-shape
snapshot of `PoolMetrics` on a refresh loop. Sufficient for Day 10's
1-hour live integration test and for any operator running over SSH.

The dashboard is intentionally renderer-first: `render_dashboard` is a
pure function from `PoolMetrics` to a string, so the formatting is
unit-testable. `run_dashboard` is just the async refresh wrapper.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

from phantom.kalshi.pool.frame import RejectionReason
from phantom.kalshi.pool.pool import Pool, PoolMetrics

_BORDER = "=" * 60


def render_dashboard(
    metrics: PoolMetrics,
    *,
    title: str = "PHANTOM COPY — pool snapshot",
    timestamp: str | None = None,
) -> str:
    """Render a `PoolMetrics` snapshot as a fixed-shape, human-readable block.

    Output is deterministic for a given input: timestamp is included if
    provided, otherwise omitted (so tests don't need to clock-mock).
    """
    lines: list[str] = []
    lines.append(_BORDER)
    if timestamp:
        lines.append(f"  {title}  @ {timestamp}")
    else:
        lines.append(f"  {title}")
    lines.append(_BORDER)
    lines.append(f"  Live connections : {metrics.live_connections:>10}")
    lines.append(f"  Accepted ticks   : {metrics.accepted:>10}")
    lines.append("")
    lines.append("  Rejection breakdown:")
    # Stable ordering: by RejectionReason enum order, not dict iteration.
    for reason in RejectionReason:
        count = metrics.rejected_by_reason.get(reason, 0)
        lines.append(f"    {reason.value:<14} {count:>10}")
    lines.append("")
    lines.append(f"  Dedupe entries   : {metrics.dedupe_size:>10}")
    lines.append(f"  Dedupe evictions : {metrics.dedupe_evictions:>10}")
    lines.append(_BORDER)
    return "\n".join(lines)


async def run_dashboard(
    pool: Pool,
    *,
    refresh_seconds: float = 2.0,
    clear_screen: bool = True,
    out: object = None,
) -> None:
    """Print `pool.metrics` on a refresh loop. Cancel to stop.

    `clear_screen=True` (default) uses ANSI escape codes to home the cursor
    and clear the screen, producing an in-place dashboard. Set False to
    write each snapshot as a fresh block (useful for journal-style logs).
    """
    stream = out if out is not None else sys.stdout
    while True:
        if clear_screen:
            stream.write("\x1b[2J\x1b[H")
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        stream.write(render_dashboard(pool.metrics, timestamp=ts) + "\n")
        if hasattr(stream, "flush"):
            stream.flush()
        await asyncio.sleep(refresh_seconds)
