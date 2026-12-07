"""ASGI middleware resolving and optionally verifying per-request MCP auth context."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from starlette.types import ASGIApp, Receive, Scope, Send

from core_mcp.domain.auth import (
    MCPAuthContext,
    current_auth_context,
    has_required_scopes,
    resolve_auth_from_headers,
)
from core_mcp.domain.ports import TokenVerifier


def _extract_credential(headers: Mapping[str, str]) -> str | None:
    auth_header = headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    api_key = headers.get("x-api-key", "").strip()
    return api_key or None


def _build_www_authenticate(
    *,
    error: str,
    description: str,
    resource_metadata_url: str | None,
    required_scopes: Sequence[str],
) -> str:
    parts = [f'error="{error}"', f'error_description="{description}"']
    if required_scopes:
        parts.append(f'scope="{" ".join(required_scopes)}"')
    if resource_metadata_url:
        parts.append(f'resource_metadata="{resource_metadata_url}"')
    return "Bearer " + ", ".join(parts)


async def _send_json_error(
    send: Send,
    *,
    status: int,
    error: str,
    detail: str,
    www_authenticate: str,
) -> None:
    body = json.dumps({"error": error, "detail": detail}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"www-authenticate", www_authenticate.encode("latin-1")),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class MCPAuthMiddleware:
    """Pure ASGI middleware extracting and optionally verifying MCP caller credentials."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        token_verifier: TokenVerifier | None = None,
        require_auth: bool = False,
        protected_paths: Sequence[str] = ("/mcp",),
        resource_metadata_url: str | None = None,
        required_scopes: Sequence[str] = (),
    ) -> None:
        self.app = app
        self._token_verifier = token_verifier
        self._require_auth = require_auth
        self._protected_paths = tuple(protected_paths)
        self._resource_metadata_url = resource_metadata_url
        self._required_scopes = tuple(required_scopes)

    def _is_protected(self, path: str) -> bool:
        return any(
            path == prefix or path.startswith(f"{prefix}/")
            for prefix in self._protected_paths
        )

    async def _resolve_context(
        self, headers: Mapping[str, str], *, is_protected: bool
    ) -> tuple[MCPAuthContext | None, tuple[int, str, str, str] | None]:
        if self._token_verifier is None:
            ctx = resolve_auth_from_headers(headers)
            if self._require_auth and is_protected and not (ctx.bearer_token or ctx.api_key):
                return None, (401, "invalid_token", "Authentication required", "invalid_token")
            return ctx, None

        credential = _extract_credential(headers)
        if credential is None:
            if self._require_auth and is_protected:
                return None, (401, "invalid_token", "Missing bearer token", "invalid_token")
            return MCPAuthContext(transport="streamable-http"), None

        verified = await self._token_verifier.verify_token(credential)
        if verified is None:
            if is_protected or self._require_auth:
                return None, (401, "invalid_token", "Token verification failed", "invalid_token")
            return MCPAuthContext(transport="streamable-http"), None

        if is_protected and not has_required_scopes(verified, self._required_scopes):
            return None, (
                403,
                "insufficient_scope",
                "Missing required OAuth scopes",
                "insufficient_scope",
            )

        return verified, None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        ctx, err = await self._resolve_context(headers, is_protected=self._is_protected(path))
        if err is not None:
            status, error_code, detail, header_err = err
            www_auth = _build_www_authenticate(
                error=header_err,
                description=detail,
                resource_metadata_url=self._resource_metadata_url,
                required_scopes=self._required_scopes,
            )
            await _send_json_error(
                send,
                status=status,
                error=error_code,
                detail=detail,
                www_authenticate=www_auth,
            )
            return

        token = current_auth_context.set(ctx)
        try:
            await self.app(scope, receive, send)
        finally:
            current_auth_context.reset(token)
