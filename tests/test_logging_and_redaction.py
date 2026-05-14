"""Tests for src/phantom/logging.py and the redaction helpers in rest.py."""
from __future__ import annotations

from pathlib import Path

import pytest

from phantom.config import Env, Settings
from phantom.kalshi.rest import KalshiAPIError, _scrub_sensitive
from phantom.logging import configure_logging, get_logger

# -------------------- _scrub_sensitive --------------------

def test_scrub_passthrough_when_no_kalshi_headers() -> None:
    body = '{"error": {"code": "market_not_found", "message": "market not found"}}'
    assert _scrub_sensitive(body) == body


def test_scrub_json_form_redacts_key() -> None:
    body = '{"received": {"KALSHI-ACCESS-KEY": "12345678-uuid-here"}}'
    out = _scrub_sensitive(body)
    assert "12345678-uuid-here" not in out
    assert "<redacted>" in out


def test_scrub_json_form_redacts_signature() -> None:
    body = '{"hdrs":{"KALSHI-ACCESS-SIGNATURE":"abc+/=BASE64=="}}'
    out = _scrub_sensitive(body)
    assert "abc+/=BASE64==" not in out
    assert "<redacted>" in out


def test_scrub_json_form_redacts_timestamp() -> None:
    body = '{"hdrs":{"KALSHI-ACCESS-TIMESTAMP":"1715702400000"}}'
    out = _scrub_sensitive(body)
    assert "1715702400000" not in out


def test_scrub_http_form_redacts_value() -> None:
    body = "Got bad signature. KALSHI-ACCESS-KEY=abc-def-uuid please retry"
    out = _scrub_sensitive(body)
    assert "abc-def-uuid" not in out
    assert "<redacted>" in out


def test_scrub_case_insensitive() -> None:
    body = '{"kalshi-access-key": "secret-uuid"}'
    out = _scrub_sensitive(body)
    assert "secret-uuid" not in out


def test_scrub_redacts_all_three_in_one_body() -> None:
    body = (
        '{"echo":{'
        '"KALSHI-ACCESS-KEY":"k1",'
        '"KALSHI-ACCESS-SIGNATURE":"s1",'
        '"KALSHI-ACCESS-TIMESTAMP":"t1"'
        "}}"
    )
    out = _scrub_sensitive(body)
    assert "k1" not in out
    assert "s1" not in out
    assert "t1" not in out
    assert out.count("<redacted>") == 3


def test_scrub_leaves_unrelated_uuid_alone() -> None:
    body = '{"order_id": "abc-def-uuid", "status": "rejected"}'
    out = _scrub_sensitive(body)
    assert out == body


# -------------------- KalshiAPIError --------------------

def test_kalshi_api_error_stores_sanitized_body() -> None:
    raw = '{"received":{"KALSHI-ACCESS-KEY":"leaked-uuid"}}'
    err = KalshiAPIError(401, raw)
    assert "leaked-uuid" not in err.body
    assert "leaked-uuid" not in str(err)
    assert err.status_code == 401


def test_kalshi_api_error_truncates_long_body_in_message() -> None:
    raw = "x" * 2000
    err = KalshiAPIError(500, raw)
    assert len(str(err)) < 600


# -------------------- Settings.__repr__ --------------------

@pytest.fixture
def tmp_pem(tmp_path: Path) -> Path:
    pem = tmp_path / "kalshi_demo.pem"
    pem.write_bytes(b"-----BEGIN RSA PRIVATE KEY-----\nfake\n-----END RSA PRIVATE KEY-----\n")
    return pem


def _settings(tmp_pem: Path, key_id: str = "d68a5bd4-c5e7-4a35-9c2a-3f9a47174788") -> Settings:
    return Settings(
        env=Env.demo,
        kalshi_api_key_id=key_id,
        kalshi_private_key_path=tmp_pem,
        anthropic_api_key=None,
        log_level="INFO",
    )


def test_settings_repr_masks_api_key_id(tmp_pem: Path) -> None:
    s = _settings(tmp_pem)
    r = repr(s)
    assert "d68a5bd4" in r
    assert "4788" in r
    assert "c5e7-4a35-9c2a-3f9a4717" not in r


def test_settings_repr_redacts_private_key_path(tmp_pem: Path) -> None:
    s = _settings(tmp_pem)
    r = repr(s)
    assert str(tmp_pem) not in r
    assert "<redacted>" in r


def test_settings_repr_shows_env_and_log_level(tmp_pem: Path) -> None:
    s = _settings(tmp_pem)
    r = repr(s)
    assert "demo" in r
    assert "INFO" in r


def test_settings_repr_marks_anthropic_unset_vs_set(tmp_pem: Path) -> None:
    s_unset = _settings(tmp_pem)
    assert "<unset>" in repr(s_unset)
    s_set = Settings(
        env=Env.demo,
        kalshi_api_key_id="d68a5bd4-c5e7-4a35-9c2a-3f9a47174788",
        kalshi_private_key_path=tmp_pem,
        anthropic_api_key="real-secret",
        log_level="INFO",
    )
    assert "<set>" in repr(s_set)
    assert "real-secret" not in repr(s_set)


def test_settings_str_equals_repr(tmp_pem: Path) -> None:
    s = _settings(tmp_pem)
    assert str(s) == repr(s)


def test_settings_repr_short_key_id_does_not_crash(tmp_pem: Path) -> None:
    s = _settings(tmp_pem, key_id="abc")
    r = repr(s)
    assert "abc" not in r
    assert "<short>" in r


# -------------------- logging module --------------------

def test_configure_logging_runs_without_error() -> None:
    configure_logging(level="DEBUG")
    configure_logging(level="INFO", force_json=True)
    configure_logging(level="WARNING", force_json=False)


def test_get_logger_returns_usable_logger() -> None:
    configure_logging(level="INFO", force_json=True)
    log = get_logger("phantom.test")
    # Bound logger should accept arbitrary kwargs without raising.
    log.info("test_event", foo="bar", n=1)
    log.error("test_error", error="boom")


def test_logging_unknown_level_falls_back_to_info() -> None:
    """An unknown level string should not crash configure_logging."""
    configure_logging(level="NONSENSE")
    log = get_logger("phantom.test")
    log.info("should_work")
