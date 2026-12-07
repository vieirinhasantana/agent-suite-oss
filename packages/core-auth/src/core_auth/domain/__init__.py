"""Pure domain primitives for agent-suite-core-auth."""

from core_auth.domain.exceptions import AuthVerificationError
from core_auth.domain.hashing import canonical_json, canonical_sha256
from core_auth.domain.models import TrustAttestationPayload

__all__ = [
    "AuthVerificationError",
    "TrustAttestationPayload",
    "canonical_json",
    "canonical_sha256",
]
