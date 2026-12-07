"""Verifiable post-quantum trust attestation JWT signing and verification."""

from __future__ import annotations

from collections.abc import Collection

from core_auth.domain.exceptions import AuthVerificationError
from core_auth.domain.models import TrustAttestationPayload
from core_auth.infrastructure.jwt_codec import sign_jwt, verify_jwt
from core_auth.infrastructure.keys import MLDSAKeyPair, PublicKeyInput


def sign_attestation(payload: TrustAttestationPayload, keypair: MLDSAKeyPair) -> str:
    """Sign a trust attestation payload as an ML-DSA-65 JWT."""
    claims = {
        "jti": payload.attestation_id,
        "iat": int(payload.issued_at.timestamp()),
        "exp": int(payload.expires_at.timestamp()),
        "attestation": payload.model_dump(mode="json"),
    }
    return sign_jwt(
        claims,
        keypair,
        issuer=payload.issuer,
        subject=payload.agent_id,
        headers={"typ": "vc+jwt"},
    )


def verify_attestation(
    token: str,
    public_key: PublicKeyInput,
    *,
    required_level: str | None = None,
    expected_agent_id: str | None = None,
    expected_card_hash: str | None = None,
    revoked_ids: Collection[str] | None = None,
) -> TrustAttestationPayload:
    """Verify a signed trust attestation token against optional level, agent, and revocation."""
    claims = verify_jwt(token, public_key)
    raw = claims.get("attestation")
    if not isinstance(raw, dict):
        raise AuthVerificationError("Attestation claim missing or malformed")
    try:
        payload = TrustAttestationPayload.model_validate(raw)
    except Exception as exc:
        raise AuthVerificationError(f"Invalid attestation payload: {exc}") from exc

    if revoked_ids is not None and payload.attestation_id in revoked_ids:
        raise AuthVerificationError(f"Attestation {payload.attestation_id!r} has been revoked")
    if required_level is not None and payload.level != required_level:
        raise AuthVerificationError(
            f"Expected attestation level {required_level!r}, got {payload.level!r}"
        )
    if expected_agent_id is not None and payload.agent_id != expected_agent_id:
        raise AuthVerificationError(
            f"Expected agent_id={expected_agent_id!r}, got {payload.agent_id!r}"
        )
    if expected_card_hash is not None and payload.agent_card_hash != expected_card_hash:
        raise AuthVerificationError("Agent Card hash mismatch in trust attestation")
    return payload
