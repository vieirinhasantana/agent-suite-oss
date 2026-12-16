"""Pure out-of-band authentication domain rules and OAuth 2.1 metadata for MCP tools."""

from __future__ import annotations

import inspect
import os
import secrets
from collections.abc import Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from typing import Any, Literal

from pydantic import BaseModel, Field

FORBIDDEN_AUTH_ARG_NAMES: frozenset[str] = frozenset(
    {
        "api_key",
        "bearer_token",
        "authorization",
        "access_token",
        "secret_key",
        "auth_token",
    }
)

FORBIDDEN_AGENT_RUNTIME_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ADMIN_SECRET",
        "AGENT_SUITE_ADMIN_SECRET",
        "EVM_PRIVATE_KEY",
        "PRIVATE_KEY",
        "WALLET_PRIVATE_KEY",
        "MNEMONIC",
        "SEED_PHRASE",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "CARD_TOKEN",
        "SIGNING_PRIVATE_KEY",
        "SIGNING_PRIVATE_KEY_PATH",
    }
)

DEFAULT_FORBIDDEN_AGENT_ENV_SUFFIXES: tuple[str, ...] = (
    "_ADMIN_SECRET",
    "_PRIVATE_KEY",
    "_PRIVATE_KEY_PATH",
    "_MNEMONIC",
    "_SEED_PHRASE",
    "_CARD_TOKEN",
    "_STRIPE_SECRET_KEY",
    "_WEBHOOK_SECRET",
    "_PAYMENT_METHOD",
)


class MCPAuthContext(BaseModel):
    """Caller identity resolved from environment (stdio), HTTP headers, or token verifier."""

    agent_id: str | None = None
    org_id: str | None = None
    api_key: str | None = None
    bearer_token: str | None = None
    transport: Literal["stdio", "streamable-http"] = "stdio"
    authenticated: bool = False
    subject: str | None = None
    issuer: str | None = None
    scopes: tuple[str, ...] = ()
    claims: dict[str, Any] = Field(default_factory=dict)


class OAuthProtectedResourceMetadata(BaseModel):
    """RFC 9728 OAuth 2.1 Protected Resource Metadata document."""

    resource: str
    authorization_servers: list[str]
    scopes_supported: list[str] = Field(default_factory=list)
    bearer_methods_supported: list[str] = Field(default_factory=lambda: ["header"])
    resource_documentation: str | None = None


current_auth_context: ContextVar[MCPAuthContext | None] = ContextVar(
    "agent_suite_mcp_auth_context", default=None
)


def get_current_auth() -> MCPAuthContext | None:
    """Return the active MCPAuthContext for the current request or stdio session."""
    return current_auth_context.get()


def has_required_scopes(
    ctx: MCPAuthContext | None, required_scopes: Sequence[str]
) -> bool:
    """Return True when required_scopes is empty or fully satisfied by ctx.scopes."""
    if not required_scopes:
        return True
    if ctx is None:
        return False
    return set(required_scopes).issubset(set(ctx.scopes))


def resolve_auth_from_env(prefix: str = "AGENT_SUITE_") -> MCPAuthContext:
    """Resolve auth context from process environment variables for stdio transport."""
    raw_scopes = os.environ.get(f"{prefix}SCOPES", "")
    scopes = tuple(s for s in raw_scopes.split() if s)
    agent_id = os.environ.get(f"{prefix}AGENT_ID") or None
    api_key = os.environ.get(f"{prefix}API_KEY") or None
    bearer_token = os.environ.get(f"{prefix}BEARER_TOKEN") or None
    return MCPAuthContext(
        agent_id=agent_id,
        org_id=os.environ.get(f"{prefix}ORG_ID") or None,
        api_key=api_key,
        bearer_token=bearer_token,
        transport="stdio",
        authenticated=bool(api_key or bearer_token),
        subject=agent_id,
        scopes=scopes,
    )


def resolve_auth_from_headers(headers: Mapping[str, str]) -> MCPAuthContext:
    """Resolve unverified auth hints from HTTP headers for legacy dev Streamable HTTP."""
    normalized = {k.lower(): v for k, v in headers.items()}
    auth_header = normalized.get("authorization", "")
    bearer: str | None = None
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip() or None

    return MCPAuthContext(
        agent_id=normalized.get("x-agent-id") or None,
        org_id=normalized.get("x-org-id") or None,
        api_key=normalized.get("x-api-key") or None,
        bearer_token=bearer,
        transport="streamable-http",
    )


def validate_tool_signature(fn: Callable[..., Any]) -> None:
    """Ensure MCP tool functions never accept credentials as tool arguments."""
    sig = inspect.signature(fn)
    bad = [name for name in sig.parameters if name.lower() in FORBIDDEN_AUTH_ARG_NAMES]
    if bad:
        raise ValueError(
            f"MCP tool {fn.__name__!r} must not declare credential parameters {bad}; "
            "use headers or environment variables via get_current_auth() instead."
        )


def verify_admin_bearer_token(authorization: str | None, admin_secret: str | None) -> bool:
    """Verify `Authorization: Bearer <admin_secret>` in constant time."""
    secret = (admin_secret or "").strip()
    if not secret or not authorization:
        return False
    scheme, sep, token = authorization.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return False
    candidate = token.strip()
    if not candidate:
        return False
    return secrets.compare_digest(candidate, secret)


def validate_admin_secret(
    admin_secret: str | None,
    *,
    agent_credentials: Collection[str] = (),
    env_var_name: str = "ADMIN_SECRET",
) -> str:
    """Fail closed when control-plane admin_secret is missing, blank, or shared with agents."""
    secret = (admin_secret or "").strip()
    if not secret:
        raise ValueError(f"{env_var_name} is required and cannot be empty")
    for raw_cred in agent_credentials:
        candidate = raw_cred.strip()
        if candidate and secrets.compare_digest(candidate, secret):
            raise ValueError(f"{env_var_name} must not match any agent credential")
    return secret


def validate_agent_runtime_env(
    env: Mapping[str, str],
    *,
    extra_forbidden_keys: Collection[str] = (),
    forbidden_suffixes: Sequence[str] = DEFAULT_FORBIDDEN_AGENT_ENV_SUFFIXES,
) -> None:
    """Reject agent runtime environments containing control-plane or payment signing secrets."""
    forbidden = FORBIDDEN_AGENT_RUNTIME_ENV_KEYS | {k.strip().upper() for k in extra_forbidden_keys}
    upper_suffixes = tuple(s.upper() for s in forbidden_suffixes)
    leaked: list[str] = []
    for raw_key, raw_val in env.items():
        if not str(raw_val).strip():
            continue
        key = raw_key.strip().upper()
        if key in forbidden or (upper_suffixes and key.endswith(upper_suffixes)):
            leaked.append(raw_key)
    if leaked:
        joined = ", ".join(sorted(leaked))
        raise ValueError(
            f"Agent runtime environment must never hold server/payment secrets: {joined}"
        )
