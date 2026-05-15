from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Env(StrEnum):
    demo = "demo"
    prod = "prod"


_REST_BASE = {
    Env.demo: "https://demo-api.kalshi.co/trade-api/v2",
    Env.prod: "https://api.elections.kalshi.com/trade-api/v2",
}

_WS_BASE = {
    Env.demo: "wss://demo-api.kalshi.co/trade-api/ws/v2",
    Env.prod: "wss://api.elections.kalshi.com/trade-api/ws/v2",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PHANTOM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
    )

    env: Env = Env.demo

    kalshi_api_key_id: str = Field(min_length=1)
    kalshi_private_key_path: Path

    # Sprint 4 Day 9 (H3) — TLS cert pinning. When set, KalshiREST passes
    # this PEM-bundle path to `httpx.AsyncClient(verify=...)`, restricting
    # the TLS trust chain to the CAs in this file (rather than the OS
    # trust store). Defaults to None (no pinning, current behavior).
    # Populate via: `openssl s_client -connect api.elections.kalshi.com:443
    # -showcerts` → save the chain as a PEM bundle → set
    # `PHANTOM_KALSHI_TLS_CA_BUNDLE=<path>` in .env.
    kalshi_tls_ca_bundle: Path | None = None

    anthropic_api_key: SecretStr | None = None

    log_level: str = "INFO"

    @property
    def rest_base(self) -> str:
        return _REST_BASE[self.env]

    @property
    def ws_base(self) -> str:
        return _WS_BASE[self.env]

    def private_key_pem(self) -> bytearray:
        """Read the private-key PEM as a mutable bytearray.

        Sprint 4 Day 9 (M1): returns `bytearray` so callers (typically
        `KalshiSigner.__init__`) can zero it after loading the key.
        The file is read directly into a pre-allocated buffer via
        `readinto`, so no intermediate immutable `bytes` object holds
        the secret content. Backward-compatible with anything that
        accepts the `bytes`/`bytearray` Buffer Protocol — both
        `KalshiSigner` and `cryptography.serialization.load_pem_private_key`
        do.
        """
        path = self.kalshi_private_key_path
        if not path.is_file():
            raise FileNotFoundError(f"Kalshi private key not found at {path}")
        size = path.stat().st_size
        buf = bytearray(size)
        with path.open("rb") as f:
            f.readinto(buf)
        return buf

    def __repr__(self) -> str:
        kid = self.kalshi_api_key_id
        kid_masked = f"{kid[:8]}…{kid[-4:]}" if len(kid) >= 12 else "<short>"
        anth = "set" if self.anthropic_api_key is not None else "unset"
        return (
            f"Settings(env={self.env.value!r}, "
            f"kalshi_api_key_id={kid_masked!r}, "
            f"kalshi_private_key_path=<redacted>, "
            f"anthropic_api_key=<{anth}>, "
            f"log_level={self.log_level!r})"
        )

    __str__ = __repr__


def load() -> Settings:
    return Settings()  # type: ignore[call-arg]
