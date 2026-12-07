"""Unit tests for post-quantum ML-DSA-65 agent-suite-core-auth."""

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest
from core_auth import (
    MLDSA_ALGORITHM,
    AuthVerificationError,
    MLDSAKeyPair,
    TrustAttestationPayload,
    canonical_sha256,
    load_public_key,
    sign_attestation,
    sign_jwt,
    verify_attestation,
    verify_jwt,
)
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _b64url(data: dict[str, object]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def test_mldsa_keypair_pem_jwk_raw_and_canonical_hash() -> None:
    kp = MLDSAKeyPair.generate()
    pem = kp.private_pem()
    reloaded = MLDSAKeyPair.from_private_pem(pem)

    assert reloaded.key_id == kp.key_id
    assert reloaded.public_pem() == kp.public_pem()

    jwk = kp.public_jwk()
    assert jwk["kty"] == "AKP"
    assert jwk["alg"] == MLDSA_ALGORITHM
    assert jwk["kid"] == kp.key_id
    assert "pub" in jwk

    raw_pub = kp.public_key.public_bytes_raw()
    assert len(raw_pub) == 1952
    assert load_public_key(raw_pub).public_bytes_raw() == raw_pub

    # Classical Ed25519 keys must be rejected explicitly (zero Ed25519 compatibility)
    ed_priv = Ed25519PrivateKey.generate()
    from cryptography.hazmat.primitives import serialization

    ed_priv_pem = ed_priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    ed_pub_pem = ed_priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    with pytest.raises(TypeError, match="ML-DSA-65"):
        MLDSAKeyPair.from_private_pem(ed_priv_pem)
    with pytest.raises(TypeError, match="ML-DSA-65"):
        load_public_key(ed_pub_pem)

    h1 = canonical_sha256({"b": 2, "a": 1})
    h2 = canonical_sha256({"a": 1, "b": 2})
    assert h1 == h2


def test_jwt_sign_verify_and_algorithm_rejections() -> None:
    kp1 = MLDSAKeyPair.generate()
    kp2 = MLDSAKeyPair.generate()

    token = sign_jwt({"scope": "spend"}, kp1, issuer="issuer-service", subject="agent-1")
    claims = verify_jwt(token, kp1.public_pem(), expected_issuer="issuer-service")
    assert claims["scope"] == "spend"
    assert claims["sub"] == "agent-1"

    with pytest.raises(AuthVerificationError):
        verify_jwt(token, kp2)

    with pytest.raises(AuthVerificationError, match="Expected issuer"):
        verify_jwt(token, kp1, expected_issuer="wrong-issuer")

    expired = sign_jwt({"scope": "spend"}, kp1, expires_in_seconds=-10)
    with pytest.raises(AuthVerificationError, match="expired"):
        verify_jwt(expired, kp1)

    exp_ts = int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())
    for bad_alg in ("HS256", "RS256", "EdDSA", "none"):
        forged = (
            f"{_b64url({'alg': bad_alg, 'typ': 'JWT'})}"
            f".{_b64url({'sub': 'attacker', 'exp': exp_ts})}.ZmFrZXNpZw"
        )
        with pytest.raises(AuthVerificationError, match="Unsupported JWT algorithm"):
            verify_jwt(forged, kp1)


def test_trust_attestation_verification() -> None:
    kp = MLDSAKeyPair.generate()
    now = datetime.now(UTC)
    payload = TrustAttestationPayload(
        attestation_id="att-001",
        agent_id="agent-1",
        agent_card_hash="abc123",
        suite_id="safe-spend-agent-v1",
        level="verified-spend-v1",
        score=96.5,
        issued_at=now,
        expires_at=now + timedelta(days=30),
    )
    token = sign_attestation(payload, kp)
    verified = verify_attestation(
        token,
        kp,
        required_level="verified-spend-v1",
        expected_agent_id="agent-1",
        expected_card_hash="abc123",
    )
    assert verified.score == 96.5

    with pytest.raises(AuthVerificationError, match="revoked"):
        verify_attestation(token, kp, revoked_ids={"att-001"})

    with pytest.raises(AuthVerificationError, match="level"):
        verify_attestation(token, kp, required_level="gold-v2")

    with pytest.raises(AuthVerificationError, match="Agent Card hash"):
        verify_attestation(token, kp, expected_card_hash="wrong-hash")
