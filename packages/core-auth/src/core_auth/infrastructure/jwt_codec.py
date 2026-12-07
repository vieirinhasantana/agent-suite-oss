"""Post-quantum ML-DSA-65 compact JWS/JWT signing and strict verification."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey

from core_auth.domain.exceptions import AuthVerificationError
from core_auth.domain.ports import JtiReplayStore
from core_auth.infrastructure.keys import (
    MLDSA_ALGORITHM,
    KeyResolverInput,
    KeyRing,
    MLDSAKeyPair,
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


def _validate_audience(claims: dict[str, Any], expected_audience: str | Sequence[str]) -> None:
    expected_set = (
        {expected_audience} if isinstance(expected_audience, str) else set(expected_audience)
    )
    raw_aud = claims.get("aud")
    if isinstance(raw_aud, str):
        token_auds = {raw_aud}
    elif isinstance(raw_aud, list) and all(isinstance(x, str) for x in raw_aud):
        token_auds = set(raw_aud)
    else:
        raise AuthVerificationError(f"JWT missing or invalid 'aud' claim: {raw_aud!r}")
    if not (token_auds & expected_set):
        raise AuthVerificationError(
            f"Expected audience in {sorted(expected_set)!r}, got {sorted(token_auds)!r}"
        )


def _validate_claims(
    claims: dict[str, Any],
    *,
    expected_issuer: str | None,
    expected_audience: str | Sequence[str] | None,
    leeway_seconds: int,
) -> float:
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

    if expected_audience is not None:
        _validate_audience(claims, expected_audience)
    return exp_ts


def _resolve_verification_key(
    public_key: KeyResolverInput, header: dict[str, Any]
) -> MLDSA65PublicKey:
    if isinstance(public_key, KeyRing):
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AuthVerificationError("JWT header missing 'kid' for KeyRing lookup")
        return public_key.resolve(kid)
    return load_public_key(public_key)


def extract_unverified_header(token: str) -> dict[str, Any]:
    """Decode and parse the unverified JOSE header of a compact JWT."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise AuthVerificationError("JWT header extraction failed: expected 3 compact JWS segments")
    header_b64, _, _ = token.split(".")
    return _parse_json_segment(header_b64, "header")


def extract_unverified_kid(token: str) -> str | None:
    """Return the unverified 'kid' JOSE header value if present."""
    kid = extract_unverified_header(token).get("kid")
    return kid if isinstance(kid, str) and kid else None


def sign_jwt(
    claims: dict[str, Any],
    keypair: MLDSAKeyPair,
    *,
    issuer: str | None = None,
    subject: str | None = None,
    audience: str | Sequence[str] | None = None,
    jwt_id: str | None = None,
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
    if audience is not None:
        aud_value: str | list[str] = (
            audience if isinstance(audience, str) else list(audience)
        )
        payload.setdefault("aud", aud_value)
    if jwt_id is not None:
        payload.setdefault("jti", jwt_id)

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
    public_key: KeyResolverInput,
    *,
    expected_issuer: str | None = None,
    expected_audience: str | Sequence[str] | None = None,
    leeway_seconds: int = 0,
    jti_store: JtiReplayStore | None = None,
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
        pub = _resolve_verification_key(public_key, header)
        pub.verify(signature, signing_input)
    except AuthVerificationError:
        raise
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise AuthVerificationError(f"JWT verification failed: {exc}") from exc

    claims = _parse_json_segment(payload_b64, "payload")
    exp_ts = _validate_claims(
        claims,
        expected_issuer=expected_issuer,
        expected_audience=expected_audience,
        leeway_seconds=leeway_seconds,
    )

    if jti_store is not None:
        jti = claims.get("jti")
        if not isinstance(jti, str) or not jti:
            raise AuthVerificationError("JWT missing required 'jti' claim for replay protection")
        if not jti_store.consume_jti(jti, expires_at=datetime.fromtimestamp(exp_ts, tz=UTC)):
            raise AuthVerificationError(f"JWT replay detected for jti={jti!r}")

    return claims
