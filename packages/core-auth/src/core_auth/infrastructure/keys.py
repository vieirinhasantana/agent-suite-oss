"""Post-quantum FIPS 204 ML-DSA-65 keypair helpers and JWK/PEM serialization."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA65PrivateKey,
    MLDSA65PublicKey,
)

MLDSA_ALGORITHM = "ML-DSA-65"
MLDSA65_PUBLIC_KEY_BYTES = 1952


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class MLDSAKeyPair:
    """Non-custodial FIPS 204 ML-DSA-65 keypair wrapper for mandates and attestations."""

    private_key: MLDSA65PrivateKey
    public_key: MLDSA65PublicKey

    @classmethod
    def generate(cls) -> MLDSAKeyPair:
        """Generate a fresh post-quantum ML-DSA-65 keypair in memory."""
        priv = MLDSA65PrivateKey.generate()
        return cls(private_key=priv, public_key=priv.public_key())

    @classmethod
    def from_private_pem(
        cls, pem_data: str | bytes, password: bytes | None = None
    ) -> MLDSAKeyPair:
        """Load an ML-DSA-65 keypair from a PKCS#8 PEM private key."""
        raw = pem_data.encode("utf-8") if isinstance(pem_data, str) else pem_data
        loaded = serialization.load_pem_private_key(raw, password=password)
        if not isinstance(loaded, MLDSA65PrivateKey):
            raise TypeError("Expected an ML-DSA-65 private key")
        return cls(private_key=loaded, public_key=loaded.public_key())

    @property
    def key_id(self) -> str:
        """Deterministic SHA-256 thumbprint of the raw ML-DSA-65 public key."""
        raw_pub = self.public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return hashlib.sha256(raw_pub).hexdigest()

    def private_pem(self, password: bytes | None = None) -> str:
        """Serialize the private key as PKCS#8 PEM."""
        encryption: serialization.KeySerializationEncryption = (
            serialization.BestAvailableEncryption(password)
            if password is not None
            else serialization.NoEncryption()
        )
        return self.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=encryption,
        ).decode("utf-8")

    def public_pem(self) -> str:
        """Serialize the public key as SubjectPublicKeyInfo PEM."""
        return self.public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")

    def public_jwk(self) -> dict[str, Any]:
        """Export the public key as a COSE/JOSE AKP JWK for ML-DSA-65."""
        raw_pub = self.public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return {
            "kty": "AKP",
            "alg": MLDSA_ALGORITHM,
            "pub": _b64url_encode(raw_pub),
            "kid": self.key_id,
            "use": "sig",
        }


PublicKeyInput = MLDSA65PublicKey | MLDSAKeyPair | str | bytes


def load_public_key(key: PublicKeyInput) -> MLDSA65PublicKey:
    """Normalize a public key from MLDSAKeyPair, cryptography object, PEM, or raw bytes."""
    if isinstance(key, MLDSA65PublicKey):
        return key
    if isinstance(key, MLDSAKeyPair):
        return key.public_key
    raw = key.encode("utf-8") if isinstance(key, str) else key
    if len(raw) == MLDSA65_PUBLIC_KEY_BYTES and b"BEGIN PUBLIC KEY" not in raw:
        return MLDSA65PublicKey.from_public_bytes(raw)
    loaded = serialization.load_pem_public_key(raw)
    if not isinstance(loaded, MLDSA65PublicKey):
        raise TypeError("Expected an ML-DSA-65 public key")
    return loaded
