"""AP2 mandate signing and verification use cases."""

from __future__ import annotations

from collections.abc import Collection, Sequence

from core_auth import (
    AuthVerificationError,
    KeyResolverInput,
    MLDSAKeyPair,
    RevocationStore,
    sign_jwt,
    verify_jwt,
)

from core_ap2.domain.models import AP2MandatePayload, MandateType, SignedMandate


def sign_mandate(
    payload: AP2MandatePayload,
    keypair: MLDSAKeyPair,
    *,
    issuer: str = "agent-suite-oss",
    audience: str | Sequence[str] | None = None,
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
        audience=audience,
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
    public_key: KeyResolverInput,
    *,
    expected_type: MandateType | None = None,
    expected_agent_id: str | None = None,
    expected_issuer: str | None = None,
    expected_audience: str | Sequence[str] | None = None,
    expected_parent_hash: str | None = None,
    revoked_ids: Collection[str] | None = None,
    revocation_store: RevocationStore | None = None,
) -> AP2MandatePayload:
    """Verify an AP2 mandate JWT, validate hash integrity, and return its payload."""
    claims = verify_jwt(
        token,
        public_key,
        expected_issuer=expected_issuer,
        expected_audience=expected_audience,
    )
    raw_mandate = claims.get("mandate")
    if not isinstance(raw_mandate, dict):
        raise AuthVerificationError("Mandate claim missing or malformed")
    try:
        payload = AP2MandatePayload.model_validate(raw_mandate)
    except Exception as exc:
        raise AuthVerificationError(f"Invalid mandate payload: {exc}") from exc

    if (revoked_ids is not None and payload.mandate_id in revoked_ids) or (
        revocation_store is not None and revocation_store.is_revoked(payload.mandate_id)
    ):
        raise AuthVerificationError(f"Mandate {payload.mandate_id!r} has been revoked")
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
