from __future__ import annotations

import base64
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from phantom.auth import KalshiSigner, canonical_string
from phantom.config import Env, Settings


@pytest.fixture(scope="module")
def rsa_keypair() -> tuple[bytes, rsa.RSAPublicKey]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem, private.public_key()


def test_canonical_string_has_no_separators() -> None:
    msg = canonical_string(1715702400000, "GET", "/trade-api/v2/portfolio/balance")
    assert msg == b"1715702400000GET/trade-api/v2/portfolio/balance"


def test_canonical_string_uppercases_method() -> None:
    assert canonical_string(1, "get", "/x") == b"1GET/x"
    assert canonical_string(1, "post", "/x") == b"1POST/x"


def test_canonical_string_excludes_query() -> None:
    msg = canonical_string(1715702400000, "GET", "/trade-api/v2/markets?limit=5&status=open")
    assert msg == b"1715702400000GET/trade-api/v2/markets"


def test_canonical_string_excludes_fragment() -> None:
    msg = canonical_string(1715702400000, "GET", "/x#frag")
    assert msg == b"1715702400000GET/x"


def test_canonical_string_handles_percent_encoded_path() -> None:
    """Percent-encoded chars in the path remain literal in the signing string.

    Kalshi tickers don't currently contain special chars, but locking this
    down protects against future endpoints with reserved chars.
    """
    msg = canonical_string(1, "GET", "/markets/KX%2DBTC/orders")
    assert msg == b"1GET/markets/KX%2DBTC/orders"


def test_canonical_string_preserves_unicode_via_utf8() -> None:
    """Non-ASCII path bytes encode as UTF-8 in the signing string.

    Kalshi paths are ASCII-only by spec, but the encoder is UTF-8 by default;
    this locks down the behavior so a future refactor doesn't silently change
    to e.g. latin-1.
    """
    msg = canonical_string(1, "GET", "/markets/föö")
    assert msg == b"1GET/markets/" + "föö".encode()


def test_canonical_string_path_with_query_and_fragment_strips_both() -> None:
    msg = canonical_string(1, "GET", "/markets/X?cursor=abc&limit=5#anchor")
    assert msg == b"1GET/markets/X"


def test_canonical_string_root_path() -> None:
    msg = canonical_string(1, "GET", "/")
    assert msg == b"1GET/"


def test_canonical_string_empty_path() -> None:
    """Empty path is valid input — produces just timestamp+method."""
    msg = canonical_string(1, "GET", "")
    assert msg == b"1GET"


def test_signer_rejects_empty_key_id(rsa_keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    pem, _ = rsa_keypair
    with pytest.raises(ValueError):
        KalshiSigner("", pem)


def test_signer_rejects_non_rsa_pem() -> None:
    from cryptography.hazmat.primitives.asymmetric import ed25519

    bad = ed25519.Ed25519PrivateKey.generate().private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    with pytest.raises(TypeError):
        KalshiSigner("kid", bad)


def test_signer_rejects_small_rsa_key() -> None:
    small = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = small.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    with pytest.raises(ValueError, match="2048-bit minimum"):
        KalshiSigner("kid", pem)


def test_sign_then_verify_with_public_key(rsa_keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    pem, pub = rsa_keypair
    signer = KalshiSigner("kid-1", pem)
    h = signer.sign("GET", "/trade-api/v2/portfolio/balance", timestamp_ms=1715702400000)
    sig = base64.b64decode(h.signature)
    msg = canonical_string(1715702400000, "GET", "/trade-api/v2/portfolio/balance")
    pub.verify(
        sig,
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_tampered_message_fails_verification(rsa_keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    from cryptography.exceptions import InvalidSignature

    pem, pub = rsa_keypair
    signer = KalshiSigner("kid-1", pem)
    h = signer.sign("GET", "/trade-api/v2/portfolio/balance", timestamp_ms=1715702400000)
    sig = base64.b64decode(h.signature)
    tampered = canonical_string(1715702400000, "GET", "/trade-api/v2/portfolio/positions")
    with pytest.raises(InvalidSignature):
        pub.verify(
            sig,
            tampered,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )


def test_tampered_signature_fails_verification(rsa_keypair: tuple[bytes, rsa.RSAPublicKey]) -> None:
    from cryptography.exceptions import InvalidSignature

    pem, pub = rsa_keypair
    signer = KalshiSigner("kid-1", pem)
    h = signer.sign("GET", "/x", timestamp_ms=1715702400000)
    sig = bytearray(base64.b64decode(h.signature))
    sig[0] ^= 0xFF
    msg = canonical_string(1715702400000, "GET", "/x")
    with pytest.raises(InvalidSignature):
        pub.verify(
            bytes(sig),
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )


def test_signed_headers_dict_uses_exact_kalshi_header_names(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    pem, _ = rsa_keypair
    signer = KalshiSigner("kid-2", pem)
    headers = signer.sign("GET", "/x").as_dict()
    assert set(headers.keys()) == {
        "KALSHI-ACCESS-KEY",
        "KALSHI-ACCESS-SIGNATURE",
        "KALSHI-ACCESS-TIMESTAMP",
    }
    assert headers["KALSHI-ACCESS-KEY"] == "kid-2"
    assert headers["KALSHI-ACCESS-TIMESTAMP"].isdigit()


def test_two_signatures_for_same_input_differ_due_to_salt(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """PSS is randomized; same input yields different signatures, both valid."""
    pem, pub = rsa_keypair
    signer = KalshiSigner("kid", pem)
    h1 = signer.sign("GET", "/x", timestamp_ms=1)
    h2 = signer.sign("GET", "/x", timestamp_ms=1)
    assert h1.signature != h2.signature
    msg = canonical_string(1, "GET", "/x")
    pad = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
    pub.verify(base64.b64decode(h1.signature), msg, pad, hashes.SHA256())
    pub.verify(base64.b64decode(h2.signature), msg, pad, hashes.SHA256())


# -------------------- Wire-format fixtures (C-6) --------------------

def test_signature_byte_length_matches_rsa_modulus_bytes(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """A 2048-bit RSA-PSS signature is exactly 256 bytes after b64-decode.

    Any future refactor changing key size, hash, or padding will alter this.
    Lock it down.
    """
    pem, _ = rsa_keypair
    signer = KalshiSigner("kid", pem)
    h = signer.sign("GET", "/trade-api/v2/portfolio/balance", timestamp_ms=1715702400000)
    sig_bytes = base64.b64decode(h.signature)
    assert len(sig_bytes) == 256  # 2048 bits / 8


def test_kalshi_documented_canonical_example_matches() -> None:
    """Verbatim canonical-string example pulled from Kalshi's starter SDK docs.

    If this fails after a refactor, our canonical-string construction has
    diverged from Kalshi's documented spec.
    """
    msg = canonical_string(1715702400000, "GET", "/trade-api/v2/portfolio/balance")
    assert msg == b"1715702400000GET/trade-api/v2/portfolio/balance"


def test_signature_verifies_with_padding_constants_swapped_in_verifier(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """The literal 32 byte salt and PSS.DIGEST_LENGTH sentinel must verify
    each other's signatures.

    `cryptography` treats `salt_length=32` and `salt_length=PSS.DIGEST_LENGTH`
    as equivalent for SHA-256 today. If a library upgrade ever divorces them,
    this test will fail and we'll know to pin the version.
    """
    pem, pub = rsa_keypair
    signer = KalshiSigner("kid", pem)
    h = signer.sign("GET", "/x", timestamp_ms=1715702400000)
    sig = base64.b64decode(h.signature)
    msg = canonical_string(1715702400000, "GET", "/x")
    # Verifier uses the integer 32 instead of the sentinel — must still verify.
    pub.verify(
        sig, msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
        hashes.SHA256(),
    )


_TS = b"1715702400000"

@pytest.mark.parametrize(
    "method,path,expected",
    [
        ("GET", "/trade-api/v2/portfolio/balance",
         _TS + b"GET/trade-api/v2/portfolio/balance"),
        ("POST", "/trade-api/v2/portfolio/orders",
         _TS + b"POST/trade-api/v2/portfolio/orders"),
        ("DELETE", "/trade-api/v2/portfolio/orders/ord_abc123",
         _TS + b"DELETE/trade-api/v2/portfolio/orders/ord_abc123"),
        ("GET", "/trade-api/ws/v2",
         _TS + b"GET/trade-api/ws/v2"),
    ],
)
def test_canonical_string_for_common_kalshi_endpoints(
    method: str, path: str, expected: bytes
) -> None:
    """Lock down the exact wire format for endpoints Phase 0 + Sprint 1 use."""
    assert canonical_string(1715702400000, method, path) == expected


# -------------------- Sprint 4 Day 9 (M1): PEM zeroization --------------------

def test_signer_zeros_bytearray_pem_after_init(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """M1: a mutable bytearray PEM input is zeroed in place after init.

    This is the primary defense — callers that pass a bytearray (e.g.
    Settings.private_key_pem()) get the secret wiped from memory once
    the RSAPrivateKey object has been built.
    """
    pem_bytes, _ = rsa_keypair
    pem_mutable = bytearray(pem_bytes)
    original_len = len(pem_mutable)
    KalshiSigner("kid", pem_mutable)
    assert len(pem_mutable) == original_len  # length preserved
    assert all(b == 0 for b in pem_mutable)  # contents zeroed


def test_signer_does_not_modify_immutable_bytes_pem(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """Backward compat: passing `bytes` (immutable) still works.

    Python `bytes` can't be zeroed; the signer accepts them for the
    existing call sites but doesn't attempt to mutate the input.
    """
    pem_bytes, _ = rsa_keypair
    pem_copy = bytes(pem_bytes)  # explicit copy
    KalshiSigner("kid", pem_copy)
    assert pem_copy == pem_bytes  # unchanged


def test_signer_can_sign_after_bytearray_pem_zeroed(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey],
) -> None:
    """The key object survives PEM zeroization; sign() still produces valid sigs.

    Confirms that the RSAPrivateKey is independent of the PEM buffer —
    once load_pem_private_key has returned, the PEM can be wiped without
    affecting subsequent signs.
    """
    pem_bytes, pub = rsa_keypair
    pem_mutable = bytearray(pem_bytes)
    signer = KalshiSigner("kid", pem_mutable)
    assert all(b == 0 for b in pem_mutable)  # PEM gone

    headers = signer.sign("GET", "/x", timestamp_ms=1)
    sig = base64.b64decode(headers.signature)
    pub.verify(
        sig,
        canonical_string(1, "GET", "/x"),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_settings_private_key_pem_returns_zeroable_bytearray(
    rsa_keypair: tuple[bytes, rsa.RSAPublicKey], tmp_path: Path,
) -> None:
    """End-to-end M1: Settings → bytearray → signer zeroes it on init."""
    pem_bytes, _ = rsa_keypair
    pem_file = tmp_path / "key.pem"
    pem_file.write_bytes(pem_bytes)

    settings = Settings(
        env=Env.demo,
        kalshi_api_key_id="kid-1234567890ab",
        kalshi_private_key_path=pem_file,
        anthropic_api_key=None,
        log_level="INFO",
    )

    pem_loaded = settings.private_key_pem()
    assert isinstance(pem_loaded, bytearray)
    assert bytes(pem_loaded) == pem_bytes  # same content as on disk

    KalshiSigner(settings.kalshi_api_key_id, pem_loaded)
    assert all(b == 0 for b in pem_loaded)  # signer wiped it
