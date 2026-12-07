"""Post-quantum ML-DSA-65 compact JWS/JWT signing and strict verification."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidSignature

from core_auth.domain.exceptions import AuthVerificationError
from core_auth.infrastructure.keys import (
    MLDSA_ALGORITHM,
    MLDSAKeyPair,
    PublicKeyInput,
    load_public_key,
)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not segment:
        raise AuthVerificationError("JWT segment must not be empty")
    padded = segment + ("=" * (-len(segment) % 4))
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise AuthVerificationError(f"Malformed base64url JWT segment: {exc}") from exc


def _parse_json_segment(segment: str, label: str) -> dict[str, Any]:
    try:
        obj = json.loads(_b64url_decode(segment).decode("utf-8"))
    except AuthVerificationError:
        raise
    except Exception as exc:
        raise AuthVerificationError(f"Malformed JWT {label}: {exc}") from exc
    if not isinstance(obj, dict):
        raise AuthVerificationError(f"JWT {label} must decode to a JSON object")
    return obj


def _parse_numeric_claim(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AuthVerificationError(f"JWT missing or invalid numeric claim {name!r}")
    return float(value)


def _validate_claims(
    claims: dict[str, Any],
    *,
    expected_issuer: str | None,
    leeway_seconds: int,
) -> None:
    now_ts = datetime.now(UTC).timestamp()
    exp_ts = _parse_numeric_claim(claims.get("exp"), "exp")
    if now_ts - leeway_seconds > exp_ts:
        raise AuthVerificationError("JWT has expired")

    if "nbf" in claims:
        nbf_ts = _parse_numeric_claim(claims["nbf"], "nbf")
        if now_ts + leeway_seconds < nbf_ts:
            raise AuthVerificationError("JWT is not yet valid (nbf)")

    if expected_issuer is not None and claims.get("iss") != expected_issuer:
        raise AuthVerificationError(
            f"Expected issuer={expected_issuer!r}, got {claims.get('iss')!r}"
        )


def sign_jwt(
    claims: dict[str, Any],
    keypair: MLDSAKeyPair,
    *,
    issuer: str | None = None,
    subject: str | None = None,
    expires_in_seconds: int = 900,
    headers: dict[str, Any] | None = None,
) -> str:
    """Sign claims into an ML-DSA-65 compact JWT with key ID in the JOSE header."""
    now = datetime.now(UTC)
    payload: dict[str, Any] = dict(claims)
    payload.setdefault("iat", int(now.timestamp()))
    payload.setdefault("exp", int((now + timedelta(seconds=expires_in_seconds)).timestamp()))
    if issuer is not None:
        payload.setdefault("iss", issuer)
    if subject is not None:
        payload.setdefault("sub", subject)

    jose_headers: dict[str, Any] = {"typ": "JWT"}
    if headers:
        jose_headers.update(headers)
    jose_headers["alg"] = MLDSA_ALGORITHM
    jose_headers["kid"] = keypair.key_id

    header_b64 = _b64url_encode(
        json.dumps(jose_headers, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = keypair.private_key.sign(signing_input)
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def verify_jwt(
    token: str,
    public_key: PublicKeyInput,
    *,
    expected_issuer: str | None = None,
    leeway_seconds: int = 0,
) -> dict[str, Any]:
    """Verify an ML-DSA-65 compact JWT, strictly rejecting classical/other algorithms."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise AuthVerificationError("JWT verification failed: expected 3 compact JWS segments")

    header_b64, payload_b64, sig_b64 = token.split(".")
    header = _parse_json_segment(header_b64, "header")
    alg = header.get("alg")
    if alg != MLDSA_ALGORITHM:
        raise AuthVerificationError(f"Unsupported JWT algorithm: {alg!r}")

    signature = _b64url_decode(sig_b64)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    try:
        pub = load_public_key(public_key)
        pub.verify(signature, signing_input)
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise AuthVerificationError(f"JWT verification failed: {exc}") from exc

    claims = _parse_json_segment(payload_b64, "payload")
    _validate_claims(
        claims,
        expected_issuer=expected_issuer,
        leeway_seconds=leeway_seconds,
    )
    return claims
