"""Unit tests for agent-suite-core-auth."""

from datetime import UTC, datetime, timedelta

import jwt as pyjwt
import pytest
from core_auth import (
    AuthVerificationError,
    Ed25519KeyPair,
    TrustAttestationPayload,
    canonical_sha256,
    sign_attestation,
    sign_jwt,
    verify_attestation,
    verify_jwt,
)


def test_keypair_pem_jwk_and_canonical_hash() -> None:
    kp = Ed25519KeyPair.generate()
    pem = kp.private_pem()
    reloaded = Ed25519KeyPair.from_private_pem(pem)

    assert reloaded.key_id == kp.key_id
    assert reloaded.public_pem() == kp.public_pem()

    jwk = kp.public_jwk()
    assert jwk["kty"] == "OKP"
    assert jwk["crv"] == "Ed25519"
    assert jwk["alg"] == "EdDSA"
    assert jwk["kid"] == kp.key_id

    h1 = canonical_sha256({"b": 2, "a": 1})
    h2 = canonical_sha256({"a": 1, "b": 2})
    assert h1 == h2


def test_jwt_sign_verify_and_rejections() -> None:
    kp1 = Ed25519KeyPair.generate()
    kp2 = Ed25519KeyPair.generate()

    token = sign_jwt({"scope": "spend"}, kp1, issuer="issuer-service", subject="agent-1")
    claims = verify_jwt(token, kp1.public_pem(), expected_issuer="issuer-service")
    assert claims["scope"] == "spend"
    assert claims["sub"] == "agent-1"

    with pytest.raises(AuthVerificationError):
        verify_jwt(token, kp2)

    expired = sign_jwt({"scope": "spend"}, kp1, expires_in_seconds=-10)
    with pytest.raises(AuthVerificationError):
        verify_jwt(expired, kp1)

    hs256_token = pyjwt.encode(
        {"sub": "attacker", "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())},
        "weak-secret-at-least-32-bytes-long",
        algorithm="HS256",
    )
    with pytest.raises(AuthVerificationError, match="Unsupported JWT algorithm"):
        verify_jwt(hs256_token, kp1)


def test_trust_attestation_verification() -> None:
    kp = Ed25519KeyPair.generate()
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
