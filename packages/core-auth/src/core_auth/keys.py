"""Ed25519 keypair helpers and deterministic canonical hashing."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def canonical_json(data: Any) -> bytes:
    """Serialize arbitrary JSON-compatible data deterministically."""
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def canonical_sha256(data: Any) -> str:
    """Return the hex SHA-256 digest of the canonical JSON representation."""
    return hashlib.sha256(canonical_json(data)).hexdigest()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class Ed25519KeyPair:
    """Non-custodial local Ed25519 keypair wrapper for signing mandates and attestations."""

    private_key: Ed25519PrivateKey
    public_key: Ed25519PublicKey

    @classmethod
    def generate(cls) -> Ed25519KeyPair:
        """Generate a fresh Ed25519 keypair in memory."""
        priv = Ed25519PrivateKey.generate()
        return cls(private_key=priv, public_key=priv.public_key())

    @classmethod
    def from_private_pem(
        cls, pem_data: str | bytes, password: bytes | None = None
    ) -> Ed25519KeyPair:
        """Load an Ed25519 keypair from a PKCS#8 PEM private key."""
        raw = pem_data.encode("utf-8") if isinstance(pem_data, str) else pem_data
        loaded = serialization.load_pem_private_key(raw, password=password)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise TypeError("Expected an Ed25519 private key")
        return cls(private_key=loaded, public_key=loaded.public_key())

    @property
    def key_id(self) -> str:
        """Deterministic SHA-256 thumbprint of the raw 32-byte Ed25519 public key."""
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
        """Export the public key as an RFC 8037 OKP/Ed25519 JWK."""
        raw_pub = self.public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": _b64url_encode(raw_pub),
            "kid": self.key_id,
            "use": "sig",
            "alg": "EdDSA",
        }


PublicKeyInput = Ed25519PublicKey | Ed25519KeyPair | str | bytes


def load_public_key(key: PublicKeyInput) -> Ed25519PublicKey:
    """Normalize a public key from a keypair, cryptography object, PEM, or raw 32 bytes."""
    if isinstance(key, Ed25519PublicKey):
        return key
    if isinstance(key, Ed25519KeyPair):
        return key.public_key
    raw = key.encode("utf-8") if isinstance(key, str) else key
    if len(raw) == 32 and b"BEGIN PUBLIC KEY" not in raw:
        return Ed25519PublicKey.from_public_bytes(raw)
    loaded = serialization.load_pem_public_key(raw)
    if not isinstance(loaded, Ed25519PublicKey):
        raise TypeError("Expected an Ed25519 public key")
    return loaded
