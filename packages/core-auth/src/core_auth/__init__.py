"""agent-suite-core-auth public API (post-quantum ML-DSA-65)."""

from core_auth.domain.exceptions import AuthVerificationError
from core_auth.domain.hashing import canonical_json, canonical_sha256
from core_auth.domain.models import TrustAttestationPayload
from core_auth.domain.ports import JtiReplayStore, RevocationStore
from core_auth.infrastructure.attestation import sign_attestation, verify_attestation
from core_auth.infrastructure.jwt_codec import (
    extract_unverified_header,
    extract_unverified_kid,
    sign_jwt,
    verify_jwt,
)
from core_auth.infrastructure.keys import (
    MLDSA65_PUBLIC_KEY_BYTES,
    MLDSA_ALGORITHM,
    KeyResolverInput,
    KeyRing,
    MLDSAKeyPair,
    PublicKeyInput,
    compute_key_id,
    load_public_key,
    load_public_key_from_jwk,
)
from core_auth.infrastructure.revocation import (
    InMemoryJtiStore,
    InMemoryRevocationStore,
    PostgresRevocationStore,
    SQLiteJtiStore,
    SQLiteRevocationStore,
    create_revocation_store,
)
from core_auth.interfaces.jwks import build_jwks_router

__all__ = [
    "AuthVerificationError",
    "InMemoryJtiStore",
    "InMemoryRevocationStore",
    "JtiReplayStore",
    "KeyResolverInput",
    "KeyRing",
    "MLDSA65_PUBLIC_KEY_BYTES",
    "MLDSAKeyPair",
    "MLDSA_ALGORITHM",
    "PostgresRevocationStore",
    "PublicKeyInput",
    "RevocationStore",
    "SQLiteJtiStore",
    "SQLiteRevocationStore",
    "TrustAttestationPayload",
    "build_jwks_router",
    "canonical_json",
    "canonical_sha256",
    "compute_key_id",
    "create_revocation_store",
    "extract_unverified_header",
    "extract_unverified_kid",
    "load_public_key",
    "load_public_key_from_jwk",
    "sign_attestation",
    "sign_jwt",
    "verify_attestation",
    "verify_jwt",
]
