from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from phantom.auth import KalshiSigner, canonical_string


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
