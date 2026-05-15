from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def canonical_string(timestamp_ms: int, method: str, path: str) -> bytes:
    """Concatenate timestamp_ms + METHOD + path with no separators.

    The path must be the URL path component only; query strings are
    excluded from the signature per Kalshi spec.
    """
    method_upper = method.upper()
    if "?" in path or "#" in path:
        path = urlsplit(path).path
    return f"{timestamp_ms}{method_upper}{path}".encode()


@dataclass(frozen=True)
class SignedHeaders:
    access_key: str
    signature: str
    timestamp_ms: str

    def as_dict(self) -> dict[str, str]:
        return {
            "KALSHI-ACCESS-KEY": self.access_key,
            "KALSHI-ACCESS-SIGNATURE": self.signature,
            "KALSHI-ACCESS-TIMESTAMP": self.timestamp_ms,
        }


class KalshiSigner:
    """Signs Kalshi REST and WebSocket requests with RSA-PSS-256.

    Padding: PSS with MGF1(SHA-256) and salt length = digest length (32 bytes).
    Output: base64-encoded signature.

    Sprint 4 Day 9 (M1) — PEM zeroization: `__init__` accepts both `bytes`
    and `bytearray` for `private_key_pem`. When a `bytearray` is passed,
    its contents are zeroed in place right after the key object has been
    extracted, so the PEM doesn't linger in memory for the signer's
    lifetime. Python `bytes` are immutable and cannot be zeroed; callers
    that care about PEM lifetime should pass a `bytearray` (see
    `Settings.private_key_pem()`, which returns one).
    """

    def __init__(
        self, access_key_id: str, private_key_pem: bytes | bytearray,
    ) -> None:
        if not access_key_id:
            raise ValueError("access_key_id must be non-empty")
        key = serialization.load_pem_private_key(private_key_pem, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise TypeError("Kalshi requires an RSA private key")
        if key.key_size < 2048:
            raise ValueError(f"RSA key size {key.key_size} is below the 2048-bit minimum")
        # M1: zero the PEM in place if mutable. The RSAPrivateKey object
        # we just built is opaque (OpenSSL-backed); it doesn't expose the
        # raw key material to Python, so this is the last moment we can
        # erase the PEM bytes from the caller's buffer.
        if isinstance(private_key_pem, bytearray):
            for i in range(len(private_key_pem)):
                private_key_pem[i] = 0
        self._access_key_id = access_key_id
        self._key = key

    @property
    def access_key_id(self) -> str:
        return self._access_key_id

    def sign(self, method: str, path: str, timestamp_ms: int | None = None) -> SignedHeaders:
        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        message = canonical_string(ts, method, path)
        sig = self._key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return SignedHeaders(
            access_key=self._access_key_id,
            signature=base64.b64encode(sig).decode("ascii"),
            timestamp_ms=str(ts),
        )
