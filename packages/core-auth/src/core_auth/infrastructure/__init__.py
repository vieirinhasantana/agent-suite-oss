"""Post-quantum ML-DSA-65 key and JWT/attestation adapters for agent-suite-core-auth."""

from core_auth.infrastructure.attestation import sign_attestation, verify_attestation
from core_auth.infrastructure.jwt_codec import sign_jwt, verify_jwt
from core_auth.infrastructure.keys import (
    MLDSA_ALGORITHM,
    MLDSAKeyPair,
    PublicKeyInput,
    load_public_key,
)

__all__ = [
    "MLDSAKeyPair",
    "MLDSA_ALGORITHM",
    "PublicKeyInput",
    "load_public_key",
    "sign_attestation",
    "sign_jwt",
    "verify_attestation",
    "verify_jwt",
]
