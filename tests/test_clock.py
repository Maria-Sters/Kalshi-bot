from __future__ import annotations

import email.utils
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from phantom.clock import ClockDriftError, check_clock_drift


def _date_header(when: datetime) -> str:
    """Format a datetime as RFC 7231 Date header value."""
    return email.utils.format_datetime(when)


def _mock(date_value: str | None) -> httpx.MockTransport:
    """Return a MockTransport that always responds with the given Date header."""

    def handler(_request: httpx.Request) -> httpx.Response:
        headers: dict[str, str] = {}
        if date_value is not None:
            headers["Date"] = date_value
        return httpx.Response(200, headers=headers)

    return httpx.MockTransport(handler)


async def test_drift_within_tolerance_returns_signed_drift() -> None:
    server_time = datetime.now(UTC) - timedelta(seconds=1)
    transport = _mock(_date_header(server_time))
    drift = await check_clock_drift(
        "https://example.test/api",
        max_drift_seconds=5.0,
        transport=transport,
    )
    # Local ahead of server by ~1s -> positive drift.
    assert 0.0 < drift < 5.0


async def test_drift_zero_when_clocks_match() -> None:
    transport = _mock(_date_header(datetime.now(UTC)))
    drift = await check_clock_drift(
        "https://example.test/api",
        max_drift_seconds=5.0,
        transport=transport,
    )
    assert abs(drift) < 2.0  # Date header has 1s resolution


async def test_drift_exceeded_raises() -> None:
    server_time = datetime.now(UTC) - timedelta(seconds=30)
    transport = _mock(_date_header(server_time))
    with pytest.raises(ClockDriftError) as exc_info:
        await check_clock_drift(
            "https://example.test/api",
            max_drift_seconds=5.0,
            transport=transport,
        )
    assert exc_info.value.max_drift_seconds == 5.0
    assert abs(exc_info.value.drift_seconds) > 5.0


async def test_drift_exceeded_in_the_past_direction_also_raises() -> None:
    """Server ahead of local by 30s — local is 30s behind."""
    server_time = datetime.now(UTC) + timedelta(seconds=30)
    transport = _mock(_date_header(server_time))
    with pytest.raises(ClockDriftError):
        await check_clock_drift(
            "https://example.test/api",
            max_drift_seconds=5.0,
            transport=transport,
        )


async def test_missing_date_header_raises_runtime_error() -> None:
    transport = _mock(None)
    with pytest.raises(RuntimeError, match="Date header"):
        await check_clock_drift(
            "https://example.test/api",
            max_drift_seconds=5.0,
            transport=transport,
        )


async def test_clock_drift_error_message_includes_numbers() -> None:
    server_time = datetime.now(UTC) - timedelta(seconds=10)
    transport = _mock(_date_header(server_time))
    with pytest.raises(ClockDriftError) as exc_info:
        await check_clock_drift(
            "https://example.test/api",
            max_drift_seconds=5.0,
            transport=transport,
        )
    msg = str(exc_info.value)
    assert "5.0" in msg
    assert "NTP" in msg
