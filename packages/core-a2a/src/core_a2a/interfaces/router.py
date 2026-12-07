"""FastAPI router exposing A2A Agent Card, task lifecycle, SSE streaming, and Bearer auth."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from core_a2a.application.engine import A2ATaskEngine
from core_a2a.domain.exceptions import (
    A2AError,
    IdempotencyConflictError,
    IdempotencyRequiredError,
    InvalidStateTransitionError,
    TaskNotFoundError,
    UnknownSkillError,
)
from core_a2a.domain.models import (
    TaskCancelRequest,
    TaskEnvelope,
    TaskInputSubmission,
    TaskRecord,
)
from core_a2a.domain.ports import A2ATokenVerifier

_ERROR_STATUS_MAP: dict[type[A2AError], int] = {
    UnknownSkillError: 404,
    TaskNotFoundError: 404,
    IdempotencyRequiredError: 400,
    IdempotencyConflictError: 409,
    InvalidStateTransitionError: 409,
}


def _raise_http_for_a2a_error(exc: A2AError) -> HTTPException:
    status = _ERROR_STATUS_MAP.get(type(exc), 500)
    return HTTPException(status_code=status, detail=str(exc))


async def _call_async_endpoint(fn: Callable[[], Awaitable[TaskRecord]]) -> TaskRecord:
    try:
        return await fn()
    except A2AError as exc:
        raise _raise_http_for_a2a_error(exc) from exc


async def _authenticate_request(
    request: Request,
    *,
    verifier: A2ATokenVerifier | None,
    require_auth: bool,
) -> str | None:
    if verifier is None and not require_auth:
        return None
    auth_header = request.headers.get("authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.headers.get("x-api-key", "").strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Missing Bearer token or X-API-Key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if verifier is None:
        return None
    subject = await verifier.verify_token(token)
    if subject is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired Bearer token",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )
    return subject


def _register_task_read_routes(
    router: APIRouter,
    engine: A2ATaskEngine,
    *,
    auth_verifier: A2ATokenVerifier | None,
    require_auth: bool,
) -> None:
    @router.get("/a2a/tasks/{task_id}")
    async def get_task_endpoint(request: Request, task_id: str) -> TaskRecord:
        await _authenticate_request(
            request, verifier=auth_verifier, require_auth=require_auth
        )
        try:
            return await engine.get_task_async(task_id)
        except A2AError as exc:
            raise _raise_http_for_a2a_error(exc) from exc

    @router.get("/a2a/tasks/{task_id}/events")
    async def stream_task_events(request: Request, task_id: str) -> StreamingResponse:
        await _authenticate_request(
            request, verifier=auth_verifier, require_auth=require_auth
        )
        try:
            await engine.get_task_async(task_id)
        except A2AError as exc:
            raise _raise_http_for_a2a_error(exc) from exc

        async def event_generator() -> AsyncIterator[str]:
            async for item in engine.subscribe(task_id):
                yield f"event: task-update\ndata: {item.model_dump_json()}\n\n"

        return StreamingResponse(event_generator(), media_type="text/event-stream")


def build_a2a_router(
    engine: A2ATaskEngine,
    *,
    auth_verifier: A2ATokenVerifier | None = None,
    require_auth: bool = False,
) -> APIRouter:
    """Build a FastAPI APIRouter exposing Agent Card, task endpoints, and SSE events."""
    router = APIRouter()

    @router.get("/.well-known/agent-card.json")
    async def get_agent_card() -> JSONResponse:
        card = engine.agent_card()
        return JSONResponse(content=card.model_dump(by_alias=True, exclude_none=True))

    @router.post("/a2a/tasks")
    async def post_task(
        request: Request,
        envelope: TaskEnvelope,
        async_mode: bool = Query(default=False),
    ) -> JSONResponse:
        verified_subject = await _authenticate_request(
            request, verifier=auth_verifier, require_auth=require_auth
        )
        if verified_subject not in (None, "*") and envelope.caller_agent_id != verified_subject:
            raise HTTPException(
                status_code=403,
                detail="caller_agent_id does not match authenticated token subject",
            )
        if async_mode:
            record = await _call_async_endpoint(lambda: engine.submit_task_async(envelope))
            return JSONResponse(status_code=202, content=record.model_dump(mode="json"))
        record = await _call_async_endpoint(lambda: engine.submit_task(envelope))
        return JSONResponse(status_code=200, content=record.model_dump(mode="json"))

    _register_task_read_routes(
        router, engine, auth_verifier=auth_verifier, require_auth=require_auth
    )

    @router.post("/a2a/tasks/{task_id}/cancel")
    async def cancel_task_endpoint(
        request: Request, task_id: str, body: TaskCancelRequest | None = None
    ) -> TaskRecord:
        await _authenticate_request(
            request, verifier=auth_verifier, require_auth=require_auth
        )
        reason = body.reason if body is not None else None
        return await _call_async_endpoint(lambda: engine.cancel_task(task_id, reason=reason))

    @router.post("/a2a/tasks/{task_id}/input")
    async def provide_input_endpoint(
        request: Request, task_id: str, body: TaskInputSubmission
    ) -> TaskRecord:
        await _authenticate_request(
            request, verifier=auth_verifier, require_auth=require_auth
        )
        return await _call_async_endpoint(lambda: engine.provide_input(task_id, body.input))

    return router
