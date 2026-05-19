"""Tests for the CF Benchmarks BRTI WS client.

Live WS interaction is NOT unit-tested - that requires either a
recorded fixture or a real network call. The two pure functions
(_parse_tick, _basic_auth_header) are tested here. Higher-level
async behavior is verified manually via scripts/probe_brti.py.
"""
from __future__ import annotations

import base64

from phantom.sources.brti import (
    BRTI_PUBLIC_API_KEY_ID,
    BRTI_PUBLIC_API_KEY_PASSWORD,
    BRTI_WS_URL,
    BRTITick,
    _basic_auth_header,
    _parse_tick,
)

# -------------------- _parse_tick --------------------


def test_parse_tick_happy_path() -> None:
    payload = {
        "type": "value",
        "time": 1779150357000,
        "id": "BRTI",
        "value": "77206.55",
    }
    tick = _parse_tick(payload, received_at_ms=1779150357100)
    assert tick == BRTITick(
        time_ms=1779150357000,
        value=77206.55,
        received_at_ms=1779150357100,
    )


def test_parse_tick_value_as_number_also_works() -> None:
    """Float-typed value (not string) parses correctly."""
    payload = {
        "type": "value", "time": 1, "id": "BRTI", "value": 77000.0,
    }
    tick = _parse_tick(payload, 100)
    assert tick is not None
    assert tick.value == 77000.0


def test_parse_tick_skips_non_value_frames() -> None:
    """Subscribe ACK and unknown-type frames return None."""
    ack = {"type": "subscribe", "id": "BRTI", "stream": "value", "success": True}
    assert _parse_tick(ack, 100) is None
    unknown = {"type": "unknown", "reason": "Unrecognised cmd"}
    assert _parse_tick(unknown, 100) is None


def test_parse_tick_skips_wrong_index_id() -> None:
    """Only BRTI ticks are recognized (defensive against future cross-stream)."""
    payload = {
        "type": "value", "time": 1, "id": "BRR", "value": "77000.0",
    }
    assert _parse_tick(payload, 100) is None


def test_parse_tick_returns_none_on_malformed_time() -> None:
    payload = {"type": "value", "time": "not_a_number", "id": "BRTI", "value": "1"}
    assert _parse_tick(payload, 100) is None


def test_parse_tick_returns_none_on_malformed_value() -> None:
    payload = {"type": "value", "time": 1, "id": "BRTI", "value": "not_a_number"}
    assert _parse_tick(payload, 100) is None


def test_parse_tick_returns_none_on_non_dict_payload() -> None:
    assert _parse_tick("not a dict", 100) is None
    assert _parse_tick(None, 100) is None
    assert _parse_tick([1, 2, 3], 100) is None


def test_parse_tick_missing_required_fields() -> None:
    assert _parse_tick({"type": "value", "id": "BRTI"}, 100) is None
    assert _parse_tick({"type": "value", "time": 1}, 100) is None
    assert _parse_tick({}, 100) is None


# -------------------- _basic_auth_header --------------------


def test_basic_auth_header_matches_rfc7617() -> None:
    """HTTP Basic auth header is base64(id:password) per RFC 7617."""
    header = _basic_auth_header("user", "pass")
    assert "Authorization" in header
    raw = header["Authorization"]
    assert raw.startswith("Basic ")
    decoded = base64.b64decode(raw[len("Basic "):]).decode()
    assert decoded == "user:pass"


def test_basic_auth_header_with_public_creds() -> None:
    """Sanity: header constructed with the embedded public credentials decodes
    to the expected id:password pair."""
    header = _basic_auth_header(
        BRTI_PUBLIC_API_KEY_ID, BRTI_PUBLIC_API_KEY_PASSWORD,
    )
    decoded = base64.b64decode(
        header["Authorization"][len("Basic "):],
    ).decode()
    assert decoded == (
        f"{BRTI_PUBLIC_API_KEY_ID}:{BRTI_PUBLIC_API_KEY_PASSWORD}"
    )


# -------------------- module surface sanity --------------------


def test_public_url_is_cfbenchmarks_wss() -> None:
    """Sanity: the WS URL is the documented CF Benchmarks endpoint."""
    assert BRTI_WS_URL == "wss://www.cfbenchmarks.com/ws/v4"


def test_public_credentials_present() -> None:
    """Sanity: the embedded credentials are non-empty strings."""
    assert BRTI_PUBLIC_API_KEY_ID
    assert BRTI_PUBLIC_API_KEY_PASSWORD
    # UUID-shape password (8-4-4-4-12)
    parts = BRTI_PUBLIC_API_KEY_PASSWORD.split("-")
    assert len(parts) == 5
    assert [len(p) for p in parts] == [8, 4, 4, 4, 12]
