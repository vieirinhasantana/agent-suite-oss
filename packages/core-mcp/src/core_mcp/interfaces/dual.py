"""Dual-protocol FastAPI app factory composing MCP, A2A, JWKS, OAuth, ops, and hardening."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager

from core_auth import KeyRing, build_jwks_router
from core_observability import MetricsRegistry, ObservabilityMiddleware
from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from core_mcp.domain.auth import OAuthProtectedResourceMetadata
from core_mcp.interfaces.hardening import (
    AdminSecretMiddleware,
    MaxBodySizeMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from core_mcp.interfaces.server import DualTransportMCPServer

ShutdownCallback = Callable[[], Awaitable[None] | None]
ReadinessCheck = Callable[[], Awaitable[bool] | bool]


async def _run_shutdown_hook(hook: ShutdownCallback) -> None:
    res = hook()
    if inspect.isawaitable(res):
        await res


async def _close_verifier(mcp_server: DualTransportMCPServer) -> None:
    verifier = getattr(mcp_server, "_token_verifier", None)
    aclose = getattr(verifier, "aclose", None)
    if callable(aclose):
        res = aclose()
        if inspect.isawaitable(res):
            await res


async def _run_readiness_check(check: ReadinessCheck) -> tuple[bool, str]:
    try:
        if inspect.iscoroutinefunction(check):
            ok = bool(await check())
        else:
            res = check()
            ok = bool(await res) if inspect.isawaitable(res) else bool(res)
        return (ok, "ok" if ok else "failed")
    except Exception as exc:
        return (False, f"error: {type(exc).__name__}")


def _attach_optional_routes(
    app: FastAPI,
    *,
    resolved_oauth: OAuthProtectedResourceMetadata | None,
    key_ring: KeyRing | None,
    a2a_router: APIRouter | None,
    extra_routers: Sequence[APIRouter],
) -> None:
    if resolved_oauth is not None:

        @app.get("/.well-known/oauth-protected-resource")
        async def oauth_protected_resource() -> JSONResponse:
            return JSONResponse(
                content=resolved_oauth.model_dump(mode="json", exclude_none=True)
            )

    if key_ring is not None:
        app.include_router(build_jwks_router(key_ring))

    if a2a_router is not None:
        app.include_router(a2a_router)

    for router in extra_routers:
        app.include_router(router)


def _attach_ops_routes(
    app: FastAPI,
    *,
    title: str,
    version: str,
    readiness_checks: Mapping[str, ReadinessCheck],
    metrics_registry: MetricsRegistry | None,
) -> None:
    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": title, "version": version}

    @app.get("/ready")
    async def ready() -> JSONResponse:
        if not readiness_checks:
            return JSONResponse(
                status_code=200,
                content={"status": "ready", "service": title, "checks": {}},
            )
        names = list(readiness_checks.keys())
        results = await asyncio.gather(
            *(_run_readiness_check(readiness_checks[name]) for name in names)
        )
        checks_map = {name: detail for name, (_, detail) in zip(names, results, strict=True)}
        all_ok = all(ok for ok, _ in results)
        return JSONResponse(
            status_code=200 if all_ok else 503,
            content={
                "status": "ready" if all_ok else "not_ready",
                "service": title,
                "checks": checks_map,
            },
        )

    if metrics_registry is not None:

        @app.get("/metrics", response_class=PlainTextResponse)
        async def metrics() -> PlainTextResponse:
            return PlainTextResponse(
                content=metrics_registry.render_prometheus(),
                media_type="text/plain; version=0.0.4; charset=utf-8",
            )


def _attach_hardening_middlewares(
    app: FastAPI,
    *,
    enable_observability: bool,
    metrics_registry: MetricsRegistry | None,
    enable_security_headers: bool,
    rate_limit_rpm: int | None,
    rate_limit_burst: int | None,
    max_request_body_bytes: int | None,
    cors_allow_origins: Sequence[str],
    admin_secret: str | None = None,
    admin_path_prefixes: Sequence[str] = ("/admin",),
    admin_path_predicate: Callable[[str], bool] | None = None,
    enforce_admin_routes: bool = False,
) -> None:
    if max_request_body_bytes is not None:
        app.add_middleware(MaxBodySizeMiddleware, max_body_bytes=max_request_body_bytes)
    if rate_limit_rpm is not None:
        app.add_middleware(
            RateLimitMiddleware,
            requests_per_minute=rate_limit_rpm,
            burst=rate_limit_burst,
        )
    if enable_security_headers:
        app.add_middleware(SecurityHeadersMiddleware)
    if enable_observability:
        app.add_middleware(ObservabilityMiddleware, metrics=metrics_registry)
    if admin_secret is not None or enforce_admin_routes:
        app.add_middleware(
            AdminSecretMiddleware,
            admin_secret=admin_secret,
            admin_path_prefixes=admin_path_prefixes,
            admin_path_predicate=admin_path_predicate,
            enforce=enforce_admin_routes,
        )
    if cors_allow_origins:
        origins = list(cors_allow_origins)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=("*" not in origins),
            allow_methods=["*"],
            allow_headers=["*"],
        )


def create_dual_protocol_app(
    *,
    title: str,
    version: str = "0.1.0",
    mcp_server: DualTransportMCPServer,
    a2a_router: APIRouter | None = None,
    extra_routers: Sequence[APIRouter] = (),
    oauth_metadata: OAuthProtectedResourceMetadata | None = None,
    key_ring: KeyRing | None = None,
    enable_observability: bool = True,
    on_shutdown: Sequence[ShutdownCallback] = (),
    readiness_checks: Mapping[str, ReadinessCheck] | None = None,
    metrics_registry: MetricsRegistry | None = None,
    enable_metrics: bool = True,
    cors_allow_origins: Sequence[str] = (),
    rate_limit_rpm: int | None = None,
    rate_limit_burst: int | None = None,
    max_request_body_bytes: int | None = None,
    enable_security_headers: bool = True,
    admin_secret: str | None = None,
    admin_path_prefixes: Sequence[str] = ("/admin",),
    admin_path_predicate: Callable[[str], bool] | None = None,
    enforce_admin_routes: bool = False,
) -> FastAPI:
    """Create a FastAPI app exposing /health, /ready, /metrics, /mcp, A2A, JWKS, and hardening."""
    shutdown_hooks = tuple(on_shutdown)
    resolved_metrics = metrics_registry or (MetricsRegistry() if enable_metrics else None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp_server.session_lifespan():
            try:
                yield
            finally:
                for hook in shutdown_hooks:
                    await _run_shutdown_hook(hook)
                await _close_verifier(mcp_server)

    app = FastAPI(title=title, version=version, lifespan=lifespan)
    resolved_oauth = oauth_metadata or mcp_server.oauth_metadata
    if resolved_oauth is not None and mcp_server.oauth_metadata is None:
        mcp_server.oauth_metadata = resolved_oauth

    mcp_server.attach_to_fastapi(app)
    _attach_ops_routes(
        app,
        title=title,
        version=version,
        readiness_checks=dict(readiness_checks or {}),
        metrics_registry=resolved_metrics,
    )
    _attach_optional_routes(
        app,
        resolved_oauth=resolved_oauth,
        key_ring=key_ring,
        a2a_router=a2a_router,
        extra_routers=extra_routers,
    )
    _attach_hardening_middlewares(
        app,
        enable_observability=enable_observability,
        metrics_registry=resolved_metrics,
        enable_security_headers=enable_security_headers,
        rate_limit_rpm=rate_limit_rpm,
        rate_limit_burst=rate_limit_burst,
        max_request_body_bytes=max_request_body_bytes,
        cors_allow_origins=cors_allow_origins,
        admin_secret=admin_secret,
        admin_path_prefixes=admin_path_prefixes,
        admin_path_predicate=admin_path_predicate,
        enforce_admin_routes=enforce_admin_routes,
    )
    app.state.metrics = resolved_metrics
    return app
