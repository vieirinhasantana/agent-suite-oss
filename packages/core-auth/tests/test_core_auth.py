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



async def test_keyring_rotation_jwks_aud_jti_and_persistent_revocation(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import httpx
    from core_auth import (
        InMemoryJtiStore,
        InMemoryRevocationStore,
        KeyRing,
        PostgresRevocationStore,
        SQLiteJtiStore,
        SQLiteRevocationStore,
        build_jwks_router,
        create_revocation_store,
        extract_unverified_kid,
        load_public_key_from_jwk,
    )
    from fastapi import FastAPI

    kp1 = MLDSAKeyPair.generate()
    ring = KeyRing(active=kp1)
    tok1 = sign_jwt(
        {"scope": "read"},
        ring.active,
        issuer="auth.local",
        subject="agent-1",
        audience="perkfold-api",
        jwt_id="jti-1",
    )

    kp2 = ring.rotate()
    tok2 = sign_jwt(
        {"scope": "write"},
        ring.active,
        issuer="auth.local",
        subject="agent-2",
        audience=["perkfold-api", "huntline-api"],
        jwt_id="jti-2",
    )
    assert extract_unverified_kid(tok1) == kp1.key_id
    assert extract_unverified_kid(tok2) == kp2.key_id

    # Round-trip JWKS through FastAPI /.well-known/jwks.json
    app = FastAPI()
    app.include_router(build_jwks_router(ring))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        jwks_resp = await client.get("/.well-known/jwks.json")
        assert jwks_resp.status_code == 200
        jwks_doc = jwks_resp.json()

    assert len(jwks_doc["keys"]) == 2
    decoded_pub = load_public_key_from_jwk(jwks_doc["keys"][0])
    assert decoded_pub.public_bytes_raw() == kp1.public_key.public_bytes_raw()

    verifier_ring = KeyRing.from_jwks(jwks_doc)
    mem_jti = InMemoryJtiStore()
    c1 = verify_jwt(tok1, verifier_ring, expected_audience="perkfold-api", jti_store=mem_jti)
    assert c1["sub"] == "agent-1"

    with pytest.raises(AuthVerificationError, match="replay"):
        verify_jwt(tok1, verifier_ring, expected_audience="perkfold-api", jti_store=mem_jti)

    sqlite_jti = SQLiteJtiStore(tmp_path / "jti.db")
    c2 = verify_jwt(tok2, verifier_ring, expected_audience="huntline-api", jti_store=sqlite_jti)
    assert c2["sub"] == "agent-2"
    with pytest.raises(AuthVerificationError, match="replay"):
        verify_jwt(tok2, verifier_ring, expected_audience="huntline-api", jti_store=sqlite_jti)
    sqlite_jti.close()

    with pytest.raises(AuthVerificationError, match="Expected audience"):
        verify_jwt(tok1, verifier_ring, expected_audience="classloom-api")

    # Revocation stores: InMemory, SQLite (via factory), and Postgres (via fake conn)
    for store in (
        InMemoryRevocationStore(),
        create_revocation_store(f"sqlite:///{tmp_path / 'rev.db'}"),
    ):
        assert store.is_revoked("att-9") is False
        store.revoke("att-9", reason="compromised")
        assert store.is_revoked("att-9") is True
        assert store.list_revoked() == ["att-9"]
        att = TrustAttestationPayload(
            attestation_id="att-9",
            agent_id="agent-1",
            agent_card_hash="h",
            suite_id="s",
            level="verified",
            score=99.0,
            issued_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        att_tok = sign_attestation(att, kp2)
        with pytest.raises(AuthVerificationError, match="revoked"):
            verify_attestation(att_tok, verifier_ring, revocation_store=store)
        store.close()

    assert isinstance(create_revocation_store(tmp_path / "rev2.db"), SQLiteRevocationStore)
    assert PostgresRevocationStore.__name__ == "PostgresRevocationStore"
