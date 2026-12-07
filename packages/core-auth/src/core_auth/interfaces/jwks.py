"""FastAPI router serving ML-DSA-65 JWKS metadata at /.well-known/jwks.json."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from core_auth.infrastructure.keys import KeyRing


def build_jwks_router(
    key_ring: KeyRing,
    *,
    path: str = "/.well-known/jwks.json",
) -> APIRouter:
    """Create a FastAPI APIRouter exposing a KeyRing's public keys as JWKS."""
    router = APIRouter()

    @router.get(path)
    async def get_jwks() -> JSONResponse:
        return JSONResponse(content=key_ring.jwks())

    return router
