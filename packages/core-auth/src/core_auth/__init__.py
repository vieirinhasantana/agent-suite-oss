"""agent-suite-core-auth public API."""

from core_auth.attestation import (
    TrustAttestationPayload,
    sign_attestation,
    verify_attestation,
)
from core_auth.jwt_utils import AuthVerificationError, sign_jwt, verify_jwt
from core_auth.keys import (
    Ed25519KeyPair,
    PublicKeyInput,
    canonical_json,
    canonical_sha256,
    load_public_key,
)

__all__ = [
    "AuthVerificationError",
    "Ed25519KeyPair",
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
