"""FastAPI router exposing A2A Agent Card and task lifecycle endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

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


def build_a2a_router(engine: A2ATaskEngine) -> APIRouter:
    """Build a FastAPI APIRouter delegating A2A endpoints to an A2ATaskEngine."""
    router = APIRouter()

    @router.get("/.well-known/agent-card.json")
    async def get_agent_card() -> JSONResponse:
        card = engine.agent_card()
        return JSONResponse(content=card.model_dump(by_alias=True, exclude_none=True))

    @router.post("/a2a/tasks")
    async def post_task(envelope: TaskEnvelope) -> TaskRecord:
        return await _call_async_endpoint(lambda: engine.submit_task(envelope))

    @router.get("/a2a/tasks/{task_id}")
    async def get_task_endpoint(task_id: str) -> TaskRecord:
        try:
            return engine.get_task(task_id)
        except A2AError as exc:
            raise _raise_http_for_a2a_error(exc) from exc

    @router.post("/a2a/tasks/{task_id}/cancel")
    async def cancel_task_endpoint(
        task_id: str, body: TaskCancelRequest | None = None
    ) -> TaskRecord:
        reason = body.reason if body is not None else None
        return await _call_async_endpoint(lambda: engine.cancel_task(task_id, reason=reason))

    @router.post("/a2a/tasks/{task_id}/input")
    async def provide_input_endpoint(
        task_id: str, body: TaskInputSubmission
    ) -> TaskRecord:
        return await _call_async_endpoint(lambda: engine.provide_input(task_id, body.input))

    return router
