"""Clock-drift detection against an HTTP server's Date header.

Kalshi's signing scheme uses millisecond timestamps. If our local clock
drifts >~5 seconds from Kalshi's, every signature gets rejected with no
obvious cause (the server says INCORRECT_API_KEY_SIGNATURE rather than
"timestamp invalid"). On a fresh VPS with stale NTP this is a real risk.

This module checks once at process startup. Subsequent drift checks during
a long-running session are out of scope (NTP daemons handle that).
"""
from __future__ import annotations

import email.utils
from datetime import UTC, datetime

import httpx

from phantom.logging import get_logger

log = get_logger(__name__)


class ClockDriftError(RuntimeError):
    """Raised when local clock drift exceeds the configured tolerance."""

    def __init__(self, drift_seconds: float, max_drift_seconds: float) -> None:
        super().__init__(
            f"Local clock drift {drift_seconds:+.1f}s exceeds "
            f"max {max_drift_seconds:.1f}s; fix NTP before running"
        )
        self.drift_seconds = drift_seconds
        self.max_drift_seconds = max_drift_seconds


async def check_clock_drift(
    url: str,
    *,
    max_drift_seconds: float = 5.0,
    timeout_seconds: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> float:
    """Compare local time to the HTTP Date header from `url`.

    Sends a HEAD request — no body, no auth needed for header inspection.
    Parses the RFC 7231 Date header from the response and computes drift
    as `local_now - server_date` (positive = local clock ahead of server).

    Args:
        url: any URL on the target server. Demo or prod Kalshi works since
            we only need the response Date header.
        max_drift_seconds: tolerance in seconds. Raises `ClockDriftError`
            if `abs(drift) > max_drift_seconds`.
        timeout_seconds: HTTP timeout. Default 5s is generous.
        transport: optional injected transport for testing.

    Returns:
        Drift in seconds (signed; positive = local ahead, negative = behind).
        Logs a WARNING if drift exceeds half the tolerance even when not raising.

    Raises:
        ClockDriftError: drift exceeds tolerance.
        RuntimeError: server did not return a Date header.
        httpx.HTTPError: network failure.
    """
    async with httpx.AsyncClient(timeout=timeout_seconds, transport=transport) as client:
        resp = await client.head(url)

    date_header = resp.headers.get("Date")
    if not date_header:
        raise RuntimeError(f"no Date header in HEAD response from {url}")

    server_dt = email.utils.parsedate_to_datetime(date_header)
    local_dt = datetime.now(UTC)
    drift = (local_dt - server_dt).total_seconds()
    abs_drift = abs(drift)

    if abs_drift > max_drift_seconds:
        log.error(
            "clock_drift_exceeded",
            drift_seconds=round(drift, 2),
            max_drift_seconds=max_drift_seconds,
            local_time=local_dt.isoformat(),
            server_time=server_dt.isoformat(),
            url=url,
        )
        raise ClockDriftError(drift, max_drift_seconds)

    if abs_drift > max_drift_seconds / 2:
        log.warning(
            "clock_drift_marginal",
            drift_seconds=round(drift, 2),
            max_drift_seconds=max_drift_seconds,
        )
    else:
        log.debug("clock_drift_ok", drift_seconds=round(drift, 2))
    return drift
