"""agent-suite-core-auth public API (post-quantum ML-DSA-65)."""

from core_auth.domain.exceptions import AuthVerificationError
from core_auth.domain.hashing import canonical_json, canonical_sha256
from core_auth.domain.models import TrustAttestationPayload
from core_auth.infrastructure.attestation import sign_attestation, verify_attestation
from core_auth.infrastructure.jwt_codec import sign_jwt, verify_jwt
from core_auth.infrastructure.keys import (
    MLDSA_ALGORITHM,
    MLDSAKeyPair,
    PublicKeyInput,
    load_public_key,
)

__all__ = [
    "AuthVerificationError",
    "MLDSAKeyPair",
    "MLDSA_ALGORITHM",
    "PublicKeyInput",
    "TrustAttestationPayload",
    "canonical_json",
    "canonical_sha256",
    "load_public_key",
    "sign_attestation",
    "sign_jwt",
    "verify_attestation",
    "verify_jwt",
]
