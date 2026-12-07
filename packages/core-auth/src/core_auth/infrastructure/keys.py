"""Post-quantum FIPS 204 ML-DSA-65 keypair, JWK decoding, and KeyRing rotation helpers."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA65PrivateKey,
    MLDSA65PublicKey,
)

from core_auth.domain.exceptions import AuthVerificationError

MLDSA_ALGORITHM = "ML-DSA-65"
MLDSA65_PUBLIC_KEY_BYTES = 1952


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not segment:
        raise AuthVerificationError("JWK base64url segment must not be empty")
    padded = segment + ("=" * (-len(segment) % 4))
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise AuthVerificationError(f"Invalid base64url in JWK: {exc}") from exc


def compute_key_id(public_key: MLDSA65PublicKey) -> str:
    """Compute the deterministic SHA-256 thumbprint for an ML-DSA-65 public key."""
    raw_pub = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return hashlib.sha256(raw_pub).hexdigest()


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
        return compute_key_id(self.public_key)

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

    def public_jwk(self, *, kid: str | None = None) -> dict[str, Any]:
        """Export the public key as a COSE/JOSE AKP JWK for ML-DSA-65."""
        raw_pub = self.public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return {
            "kty": "AKP",
            "alg": MLDSA_ALGORITHM,
            "pub": _b64url_encode(raw_pub),
            "kid": kid or self.key_id,
            "use": "sig",
        }


PublicKeyInput = MLDSA65PublicKey | MLDSAKeyPair | str | bytes


def load_public_key_from_jwk(jwk: Mapping[str, Any]) -> MLDSA65PublicKey:
    """Decode an AKP ML-DSA-65 JWK dictionary into an MLDSA65PublicKey."""
    if jwk.get("kty") != "AKP":
        raise AuthVerificationError(f"Unsupported JWK key type: {jwk.get('kty')!r}")
    if jwk.get("alg") != MLDSA_ALGORITHM:
        raise AuthVerificationError(f"Unsupported JWK algorithm: {jwk.get('alg')!r}")
    pub_b64 = jwk.get("pub")
    if not isinstance(pub_b64, str) or not pub_b64:
        raise AuthVerificationError("JWK missing 'pub' parameter")
    raw_pub = _b64url_decode(pub_b64)
    if len(raw_pub) != MLDSA65_PUBLIC_KEY_BYTES:
        raise AuthVerificationError(
            f"Expected {MLDSA65_PUBLIC_KEY_BYTES}-byte ML-DSA-65 public key, got {len(raw_pub)}"
        )
    return MLDSA65PublicKey.from_public_bytes(raw_pub)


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


class KeyRing:
    """Manages rotated ML-DSA-65 verification keys and exports RFC-compliant JWKS."""

    def __init__(
        self,
        keys: Iterable[PublicKeyInput | Mapping[str, Any]] = (),
        *,
        active: MLDSAKeyPair | None = None,
    ) -> None:
        self._keys: dict[str, MLDSA65PublicKey] = {}
        self._active: MLDSAKeyPair | None = None
        for item in keys:
            if isinstance(item, Mapping):
                self.add_jwk(item)
            else:
                self.add_public_key(item)
        if active is not None:
            self.add_keypair(active, make_active=True)

    @property
    def active(self) -> MLDSAKeyPair:
        """Return the active signing keypair, raising if none is configured."""
        if self._active is None:
            raise AuthVerificationError("KeyRing has no active signing keypair")
        return self._active

    def add_keypair(self, keypair: MLDSAKeyPair, *, make_active: bool = False) -> str:
        """Register a keypair's verification key under its kid and optionally mark it active."""
        kid = keypair.key_id
        self._keys[kid] = keypair.public_key
        if make_active or self._active is None:
            self._active = keypair
        return kid

    def add_public_key(self, key: PublicKeyInput, *, kid: str | None = None) -> str:
        """Register a public verification key under its explicit or derived kid."""
        pub = load_public_key(key)
        resolved_kid = kid or compute_key_id(pub)
        self._keys[resolved_kid] = pub
        return resolved_kid

    def add_jwk(self, jwk: Mapping[str, Any]) -> str:
        """Decode and register an AKP ML-DSA-65 JWK entry."""
        pub = load_public_key_from_jwk(jwk)
        raw_kid = jwk.get("kid")
        resolved_kid = raw_kid if isinstance(raw_kid, str) and raw_kid else compute_key_id(pub)
        self._keys[resolved_kid] = pub
        return resolved_kid

    def rotate(self, new_keypair: MLDSAKeyPair | None = None) -> MLDSAKeyPair:
        """Promote a new active signing keypair while keeping prior public keys verifiable."""
        kp = new_keypair or MLDSAKeyPair.generate()
        self.add_keypair(kp, make_active=True)
        return kp

    def resolve(self, kid: str) -> MLDSA65PublicKey:
        """Look up a registered ML-DSA-65 public key by kid."""
        pub = self._keys.get(kid)
        if pub is None:
            raise AuthVerificationError(f"Unknown signing key id {kid!r}")
        return pub

    def public_keys(self) -> dict[str, MLDSA65PublicKey]:
        """Return a shallow copy of registered kid -> MLDSA65PublicKey mappings."""
        return dict(self._keys)

    def jwks(self) -> dict[str, list[dict[str, Any]]]:
        """Export all registered public keys as a JWKS document."""
        entries: list[dict[str, Any]] = []
        for kid, pub in self._keys.items():
            raw_pub = pub.public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            entries.append(
                {
                    "kty": "AKP",
                    "alg": MLDSA_ALGORITHM,
                    "pub": _b64url_encode(raw_pub),
                    "kid": kid,
                    "use": "sig",
                }
            )
        return {"keys": entries}

    @classmethod
    def from_jwks(cls, jwks_doc: Mapping[str, Any]) -> KeyRing:
        """Construct a read-only KeyRing from a JWKS JSON dictionary."""
        raw_keys = jwks_doc.get("keys")
        if not isinstance(raw_keys, list):
            raise AuthVerificationError("JWKS document must contain a 'keys' list")
        ring = cls()
        for entry in raw_keys:
            if not isinstance(entry, Mapping):
                raise AuthVerificationError("Each JWKS entry must be a JSON object")
            ring.add_jwk(entry)
        return ring


KeyResolverInput = PublicKeyInput | KeyRing
