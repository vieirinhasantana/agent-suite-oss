"""EdDSA (Ed25519) JWT signing and strict verification helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from core_auth.keys import Ed25519KeyPair, PublicKeyInput, load_public_key


class AuthVerificationError(Exception):
    """Raised when a JWT, AP2 mandate, or trust attestation fails verification."""


def sign_jwt(
    claims: dict[str, Any],
    keypair: Ed25519KeyPair,
    *,
    issuer: str | None = None,
    subject: str | None = None,
    expires_in_seconds: int = 900,
    headers: dict[str, Any] | None = None,
) -> str:
    """Sign claims into an EdDSA JWT with the signer's key ID in the JOSE header."""
    now = datetime.now(UTC)
    payload: dict[str, Any] = dict(claims)
    payload.setdefault("iat", int(now.timestamp()))
    payload.setdefault("exp", int((now + timedelta(seconds=expires_in_seconds)).timestamp()))
    if issuer is not None:
        payload.setdefault("iss", issuer)
    if subject is not None:
        payload.setdefault("sub", subject)

    jose_headers: dict[str, Any] = {"kid": keypair.key_id}
    if headers:
        jose_headers.update(headers)

    token = jwt.encode(
        payload,
        keypair.private_key,
        algorithm="EdDSA",
        headers=jose_headers,
    )
    return token if isinstance(token, str) else token.decode("utf-8")


def verify_jwt(
    token: str,
    public_key: PublicKeyInput,
    *,
    expected_issuer: str | None = None,
    leeway_seconds: int = 0,
) -> dict[str, Any]:
    """Verify an EdDSA JWT strictly rejecting non-EdDSA algorithms."""
    try:
        unverified_header = jwt.get_unverified_header(token)
        if unverified_header.get("alg") != "EdDSA":
            raise AuthVerificationError(
                f"Unsupported JWT algorithm: {unverified_header.get('alg')!r}"
            )
        pub = load_public_key(public_key)
        decoded = jwt.decode(
            token,
            pub,
            algorithms=["EdDSA"],
            issuer=expected_issuer,
            leeway=leeway_seconds,
            options={"require": ["exp"]},
        )
        return dict(decoded)
    except AuthVerificationError:
        raise
    except (jwt.InvalidTokenError, TypeError, ValueError) as exc:
        raise AuthVerificationError(f"JWT verification failed: {exc}") from exc
