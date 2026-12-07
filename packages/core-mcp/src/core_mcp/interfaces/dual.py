"""Dual-protocol FastAPI application factory composing MCP and A2A routers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from core_mcp.interfaces.server import DualTransportMCPServer


def create_dual_protocol_app(
    *,
    title: str,
    version: str = "0.1.0",
    mcp_server: DualTransportMCPServer,
    a2a_router: APIRouter | None = None,
    extra_routers: Sequence[APIRouter] = (),
) -> FastAPI:
    """Create a FastAPI app exposing /health, /mcp (Streamable HTTP), and optional A2A routes."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp_server.session_lifespan():
            yield

    app = FastAPI(title=title, version=version, lifespan=lifespan)
    mcp_server.attach_to_fastapi(app)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": title, "version": version}

    if a2a_router is not None:
        app.include_router(a2a_router)

    for router in extra_routers:
        app.include_router(router)

    return app
