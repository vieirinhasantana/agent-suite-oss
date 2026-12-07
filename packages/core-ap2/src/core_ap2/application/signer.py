"""AP2 mandate signing and verification use cases."""

from __future__ import annotations

from core_auth import (
    AuthVerificationError,
    MLDSAKeyPair,
    PublicKeyInput,
    sign_jwt,
    verify_jwt,
)

from core_ap2.domain.models import AP2MandatePayload, MandateType, SignedMandate


def sign_mandate(
    payload: AP2MandatePayload,
    keypair: MLDSAKeyPair,
    *,
    issuer: str = "agent-suite-oss",
) -> SignedMandate:
    """Sign an AP2 mandate payload with the given ML-DSA-65 keypair."""
    digest = payload.mandate_hash()
    claims = {
        "jti": payload.mandate_id,
        "iat": int(payload.issued_at.timestamp()),
        "exp": int(payload.expires_at.timestamp()),
        "mandate_hash": digest,
        "mandate": payload.model_dump(mode="json"),
    }
    token = sign_jwt(
        claims,
        keypair,
        issuer=issuer,
        subject=payload.agent_id,
        headers={"typ": "ap2+jwt"},
    )
    return SignedMandate(
        payload=payload,
        hash=digest,
        jwt=token,
        kid=keypair.key_id,
    )


def verify_mandate(
    token: str,
    public_key: PublicKeyInput,
    *,
    expected_type: MandateType | None = None,
    expected_agent_id: str | None = None,
    expected_issuer: str | None = None,
    expected_parent_hash: str | None = None,
) -> AP2MandatePayload:
    """Verify an AP2 mandate JWT, validate hash integrity, and return its payload."""
    claims = verify_jwt(token, public_key, expected_issuer=expected_issuer)
    raw_mandate = claims.get("mandate")
    if not isinstance(raw_mandate, dict):
        raise AuthVerificationError("Mandate claim missing or malformed")
    try:
        payload = AP2MandatePayload.model_validate(raw_mandate)
    except Exception as exc:
        raise AuthVerificationError(f"Invalid mandate payload: {exc}") from exc

    if claims.get("mandate_hash") != payload.mandate_hash():
        raise AuthVerificationError("Mandate hash mismatch")
    if expected_type is not None and payload.mandate_type != expected_type:
        raise AuthVerificationError(
            f"Expected mandate_type={expected_type.value!r}, got {payload.mandate_type.value!r}"
        )
    if expected_agent_id is not None and payload.agent_id != expected_agent_id:
        raise AuthVerificationError(
            f"Expected agent_id={expected_agent_id!r}, got {payload.agent_id!r}"
        )
    if expected_parent_hash is not None and payload.parent_mandate_hash != expected_parent_hash:
        raise AuthVerificationError(
            f"Expected parent_mandate_hash={expected_parent_hash!r}, "
            f"got {payload.parent_mandate_hash!r}"
        )
    return payload
