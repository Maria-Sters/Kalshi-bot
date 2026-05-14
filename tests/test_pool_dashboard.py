"""Tests for the dashboard renderer."""
from __future__ import annotations

import asyncio
import io

from phantom.kalshi.pool import (
    PoolMetrics,
    RejectionReason,
    render_dashboard,
    run_dashboard,
)
from tests.fixtures.fake_ws import FakeWS


def _metrics(
    *,
    accepted: int = 0,
    rejected: dict | None = None,
    live: int = 0,
    dedupe_size: int = 0,
    dedupe_evictions: int = 0,
) -> PoolMetrics:
    counts = {r: 0 for r in RejectionReason}
    if rejected:
        for r, c in rejected.items():
            counts[r] = c
    return PoolMetrics(
        accepted=accepted,
        rejected_by_reason=counts,
        live_connections=live,
        dedupe_size=dedupe_size,
        dedupe_evictions=dedupe_evictions,
    )


def test_render_dashboard_returns_string() -> None:
    out = render_dashboard(_metrics())
    assert isinstance(out, str)
    assert out.count("\n") > 5


def test_render_dashboard_includes_all_rejection_reasons() -> None:
    """Every RejectionReason must appear in the breakdown, even with zero count."""
    out = render_dashboard(_metrics())
    for reason in RejectionReason:
        assert reason.value in out


def test_render_dashboard_shows_counts() -> None:
    m = _metrics(
        accepted=42,
        rejected={
            RejectionReason.FIRST_TICK: 5,
            RejectionReason.STALE: 3,
            RejectionReason.DUPLICATE: 17,
        },
        live=10, dedupe_size=99, dedupe_evictions=1,
    )
    out = render_dashboard(m)
    assert "42" in out
    assert "10" in out
    assert "99" in out
    # Reason counts present
    assert " 5" in out and " 3" in out and " 17" in out


def test_render_dashboard_with_timestamp() -> None:
    out = render_dashboard(_metrics(), timestamp="2026-05-20T12:00:00Z")
    assert "2026-05-20T12:00:00Z" in out


def test_render_dashboard_without_timestamp_omits_at() -> None:
    out = render_dashboard(_metrics())
    assert " @ " not in out  # the "title @ ts" line only appears with timestamp


def test_render_dashboard_uses_custom_title() -> None:
    out = render_dashboard(_metrics(), title="CUSTOM TITLE")
    assert "CUSTOM TITLE" in out


def test_render_dashboard_is_deterministic_for_same_input() -> None:
    m = _metrics(accepted=7)
    assert render_dashboard(m) == render_dashboard(m)


def test_render_dashboard_handles_missing_reason_keys() -> None:
    """A metrics object where some keys are absent shouldn't crash."""
    m = PoolMetrics(
        accepted=1,
        rejected_by_reason={RejectionReason.FIRST_TICK: 5},  # only one key
        live_connections=0,
        dedupe_size=0,
        dedupe_evictions=0,
    )
    out = render_dashboard(m)
    # Other reasons should still appear, with count 0.
    for reason in RejectionReason:
        assert reason.value in out


async def test_run_dashboard_writes_to_provided_stream() -> None:
    """run_dashboard should write the rendered text to `out` and respect cancellation."""
    from phantom.kalshi.pool.config import PoolConfig
    from phantom.kalshi.pool.pool import Pool
    pool = Pool(
        config=PoolConfig(),
        markets=["M"],
        connection_factory=lambda cid: lambda: FakeWS([]),
    )
    buf = io.StringIO()
    task = asyncio.create_task(
        run_dashboard(pool, refresh_seconds=0.01, clear_screen=False, out=buf),
    )
    await asyncio.sleep(0.05)  # enough for a few refreshes
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    written = buf.getvalue()
    assert len(written) > 0
    assert "PHANTOM COPY" in written
