"""Concrete MCP token verifiers: ML-DSA-65 JWT, static API keys, and OAuth 2.1 RFC 7662."""

from __future__ import annotations

import asyncio
import hmac
import inspect
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import Any

import httpx
from core_auth import (
    AuthVerificationError,
    JtiReplayStore,
    KeyResolverInput,
    RevocationStore,
    verify_jwt,
)

from core_mcp.domain.auth import MCPAuthContext
from core_mcp.domain.ports import TokenVerifier


def _extract_scopes(claims: Mapping[str, Any]) -> tuple[str, ...]:
    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        return tuple(s for s in raw_scope.split() if s)
    raw_scp = claims.get("scp")
    if isinstance(raw_scp, list):
        return tuple(str(s) for s in raw_scp if isinstance(s, str) and s)
    return ()


class MLDSAJWTVerifier:
    """Verifies Bearer JWTs signed with FIPS 204 ML-DSA-65 (supports KeyRing & revocation)."""

    def __init__(
        self,
        public_key: KeyResolverInput,
        *,
        expected_issuer: str | None = None,
        expected_audience: str | Sequence[str] | None = None,
        revocation_store: RevocationStore | None = None,
        jti_store: JtiReplayStore | None = None,
    ) -> None:
        self._public_key = public_key
        self._expected_issuer = expected_issuer
        self._expected_audience = expected_audience
        self._revocation_store = revocation_store
        self._jti_store = jti_store

    def _verify_sync(self, token: str) -> MCPAuthContext | None:
        try:
            claims = verify_jwt(
                token,
                self._public_key,
                expected_issuer=self._expected_issuer,
                expected_audience=self._expected_audience,
                jti_store=self._jti_store,
            )
        except AuthVerificationError:
            return None

        sub = claims.get("sub") if isinstance(claims.get("sub"), str) else None
        jti = claims.get("jti") if isinstance(claims.get("jti"), str) else None
        if self._revocation_store is not None and (
            (jti is not None and self._revocation_store.is_revoked(jti))
            or (sub is not None and self._revocation_store.is_revoked(sub))
        ):
            return None

        raw_agent_id = claims.get("agent_id")
        agent_id = raw_agent_id if isinstance(raw_agent_id, str) and raw_agent_id else sub
        raw_org_id = claims.get("org_id")
        org_id = raw_org_id if isinstance(raw_org_id, str) and raw_org_id else None
        iss = claims.get("iss") if isinstance(claims.get("iss"), str) else None

        return MCPAuthContext(
            authenticated=True,
            subject=sub,
            agent_id=agent_id,
            org_id=org_id,
            bearer_token=token,
            issuer=iss,
            scopes=_extract_scopes(claims),
            claims=dict(claims),
            transport="streamable-http",
        )

    async def verify_token(self, token: str) -> MCPAuthContext | None:
        """Verify an ML-DSA-65 Bearer JWT off the event loop and build MCPAuthContext."""
        return await asyncio.to_thread(self._verify_sync, token)


class StaticAPIKeyVerifier:
    """Constant-time API key verifier mapping keys to verified MCPAuthContext templates."""

    def __init__(self, keys: Mapping[str, MCPAuthContext]) -> None:
        self._keys = dict(keys)

    async def verify_token(self, token: str) -> MCPAuthContext | None:
        """Verify an API key or bearer secret in constant time."""
        for candidate, template in self._keys.items():
            if hmac.compare_digest(token, candidate):
                return template.model_copy(
                    update={
                        "authenticated": True,
                        "api_key": token,
                        "transport": "streamable-http",
                    }
                )
        return None


class OAuth2IntrospectionVerifier:
    """RFC 7662 OAuth 2.1 token introspection verifier with pooled HTTPX connections."""

    def __init__(
        self,
        introspection_url: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 5.0,
    ) -> None:
        self._url = introspection_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._external_client = client
        self._transport = transport
        self._timeout = timeout
        self._pooled_client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> OAuth2IntrospectionVerifier:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        loop = asyncio.get_running_loop()
        if (
            self._pooled_client is None
            or self._pooled_client.is_closed
            or self._client_loop is not loop
        ):
            self._pooled_client = httpx.AsyncClient(
                transport=self._transport, timeout=self._timeout
            )
            self._client_loop = loop
        return self._pooled_client

    async def aclose(self) -> None:
        """Close the internally managed pooled AsyncClient if open."""
        if self._pooled_client is not None and not self._pooled_client.is_closed:
            await self._pooled_client.aclose()
        self._pooled_client = None
        self._client_loop = None

    async def _post_introspection(self, token: str) -> httpx.Response:
        auth: httpx.Auth | httpx._client.UseClientDefault = (
            httpx.BasicAuth(self._client_id, self._client_secret)
            if self._client_id and self._client_secret
            else httpx.USE_CLIENT_DEFAULT
        )
        client = self._get_client()
        return await client.post(self._url, data={"token": token}, auth=auth)

    async def verify_token(self, token: str) -> MCPAuthContext | None:
        """Introspect token at the authorization server; return None when inactive or invalid."""
        try:
            response = await self._post_introspection(token)
        except httpx.HTTPError:
            return None
        if not response.is_success:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("active") is not True:
            return None

        sub = payload.get("sub") if isinstance(payload.get("sub"), str) else None
        client_id = payload.get("client_id") if isinstance(payload.get("client_id"), str) else None
        org_id = payload.get("org_id") if isinstance(payload.get("org_id"), str) else None
        iss = payload.get("iss") if isinstance(payload.get("iss"), str) else None

        return MCPAuthContext(
            authenticated=True,
            subject=sub or client_id,
            agent_id=sub or client_id,
            org_id=org_id,
            bearer_token=token,
            issuer=iss,
            scopes=_extract_scopes(payload),
            claims=dict(payload),
            transport="streamable-http",
        )


class CompositeTokenVerifier:
    """Tries multiple MCP TokenVerifiers in sequence, returning the first verified context."""

    def __init__(self, verifiers: Sequence[TokenVerifier]) -> None:
        self._verifiers = tuple(verifiers)

    async def verify_token(self, token: str) -> MCPAuthContext | None:
        """Try each verifier in order and return the first non-None MCPAuthContext."""
        for verifier in self._verifiers:
            ctx = await verifier.verify_token(token)
            if ctx is not None:
                return ctx
        return None

    async def aclose(self) -> None:
        """Close any child verifiers exposing an aclose() hook."""
        for verifier in self._verifiers:
            aclose = getattr(verifier, "aclose", None)
            if callable(aclose):
                res = aclose()
                if inspect.isawaitable(res):
                    await res


def build_mcp_token_verifier(
    *,
    api_keys: Sequence[str] = (),
    jwt_public_key: KeyResolverInput | None = None,
    jwt_issuer: str | None = None,
    jwt_audience: str | Sequence[str] | None = None,
    revocation_store: RevocationStore | None = None,
    jti_store: JtiReplayStore | None = None,
    default_agent_id: str = "api-client",
    default_org_id: str | None = None,
) -> TokenVerifier | None:
    """Compose a TokenVerifier from static API keys and/or an ML-DSA-65 JWT public key."""
    verifiers: list[TokenVerifier] = []
    cleaned_keys = [k.strip() for k in api_keys if k.strip()]
    if cleaned_keys:
        template = MCPAuthContext(
            authenticated=True,
            subject="api-key",
            agent_id=default_agent_id,
            org_id=default_org_id,
            scopes=("*",),
            transport="streamable-http",
        )
        verifiers.append(StaticAPIKeyVerifier({k: template for k in cleaned_keys}))
    if jwt_public_key is not None:
        verifiers.append(
            MLDSAJWTVerifier(
                jwt_public_key,
                expected_issuer=jwt_issuer,
                expected_audience=jwt_audience,
                revocation_store=revocation_store,
                jti_store=jti_store,
            )
        )
    if not verifiers:
        return None
    if len(verifiers) == 1:
        return verifiers[0]
    return CompositeTokenVerifier(verifiers)
