"""Token verifier adapters (ML-DSA-65 JWT, static API keys, composite) for A2A."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Mapping, Sequence

from core_auth import (
    AuthVerificationError,
    KeyResolverInput,
    RevocationStore,
    verify_jwt,
)

from core_a2a.domain.ports import A2ATokenVerifier


class MLDSAA2ATokenVerifier:
    """Verifies incoming A2A Bearer JWTs signed with ML-DSA-65 and returns caller identity."""

    def __init__(
        self,
        public_key: KeyResolverInput,
        *,
        expected_issuer: str | None = None,
        expected_audience: str | Sequence[str] | None = None,
        revocation_store: RevocationStore | None = None,
    ) -> None:
        self._public_key = public_key
        self._expected_issuer = expected_issuer
        self._expected_audience = expected_audience
        self._revocation_store = revocation_store

    def _verify_sync(self, token: str) -> str | None:
        try:
            claims = verify_jwt(
                token,
                self._public_key,
                expected_issuer=self._expected_issuer,
                expected_audience=self._expected_audience,
            )
        except AuthVerificationError:
            return None

        jti = claims.get("jti") if isinstance(claims.get("jti"), str) else None
        sub = claims.get("sub") if isinstance(claims.get("sub"), str) else None
        agent_id = claims.get("agent_id") if isinstance(claims.get("agent_id"), str) else None
        caller = agent_id or sub

        if self._revocation_store is not None and (
            (jti is not None and self._revocation_store.is_revoked(jti))
            or (caller is not None and self._revocation_store.is_revoked(caller))
        ):
            return None
        return caller

    async def verify_token(self, token: str) -> str | None:
        """Verify an ML-DSA-65 JWT off the event loop and return the caller identity."""
        return await asyncio.to_thread(self._verify_sync, token)


class StaticA2ATokenVerifier:
    """Constant-time API key verifier mapping keys to A2A caller subjects ('*' = wildcard)."""

    def __init__(self, tokens: Mapping[str, str]) -> None:
        self._tokens = dict(tokens)

    @classmethod
    def from_api_keys(
        cls,
        keys: Sequence[str],
        *,
        subject: str = "*",
    ) -> StaticA2ATokenVerifier:
        """Build a StaticA2ATokenVerifier granting each key the same caller subject."""
        cleaned = {key.strip(): subject for key in keys if key.strip()}
        return cls(cleaned)

    async def verify_token(self, token: str) -> str | None:
        """Return mapped subject if token matches any configured key in constant time."""
        for candidate, subject in self._tokens.items():
            if hmac.compare_digest(token, candidate):
                return subject
        return None


class CompositeA2ATokenVerifier:
    """Tries multiple A2A token verifiers in sequence, returning the first verified subject."""

    def __init__(self, verifiers: Sequence[A2ATokenVerifier]) -> None:
        self._verifiers = tuple(verifiers)

    async def verify_token(self, token: str) -> str | None:
        """Try each verifier in order and return the first verified subject."""
        for verifier in self._verifiers:
            subject = await verifier.verify_token(token)
            if subject is not None:
                return subject
        return None


def build_a2a_token_verifier(
    *,
    api_keys: Sequence[str] = (),
    jwt_public_key: KeyResolverInput | None = None,
    jwt_issuer: str | None = None,
    jwt_audience: str | Sequence[str] | None = None,
    revocation_store: RevocationStore | None = None,
) -> A2ATokenVerifier | None:
    """Compose an A2ATokenVerifier from static API keys and/or an ML-DSA-65 JWT public key."""
    verifiers: list[A2ATokenVerifier] = []
    cleaned_keys = [k.strip() for k in api_keys if k.strip()]
    if cleaned_keys:
        verifiers.append(StaticA2ATokenVerifier.from_api_keys(cleaned_keys, subject="*"))
    if jwt_public_key is not None:
        verifiers.append(
            MLDSAA2ATokenVerifier(
                jwt_public_key,
                expected_issuer=jwt_issuer,
                expected_audience=jwt_audience,
                revocation_store=revocation_store,
            )
        )
    if not verifiers:
        return None
    if len(verifiers) == 1:
        return verifiers[0]
    return CompositeA2ATokenVerifier(verifiers)
