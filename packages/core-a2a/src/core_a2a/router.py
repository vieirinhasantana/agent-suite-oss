"""A2A Server, skill registry, task lifecycle engine, and FastAPI router."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from core_a2a.models import (
    ALLOWED_TRANSITIONS,
    AgentAuthentication,
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    IdempotencyConflictError,
    IdempotencyRequiredError,
    InputRequired,
    InvalidStateTransitionError,
    TaskCancelRequest,
    TaskEnvelope,
    TaskInputSubmission,
    TaskNotFoundError,
    TaskRecord,
    TaskState,
    TaskTransition,
    UnknownSkillError,
)
from core_a2a.store import InMemoryTaskStore, TaskStore, envelope_fingerprint
from core_a2a.webhooks import WebhookDispatcher

SkillHandler = Callable[
    [TaskEnvelope, TaskRecord],
    dict[str, Any] | InputRequired | Awaitable[dict[str, Any] | InputRequired],
]


@dataclass(slots=True)
class _RegisteredSkill:
    definition: AgentSkill
    handler: SkillHandler
    require_idempotency: bool


class A2AServer:
    """Manages an Agent Card, skill handlers, and A2A task lifecycle endpoints."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        url: str,
        version: str = "0.1.0",
        auth_schemes: list[str] | None = None,
        capabilities: AgentCapabilities | None = None,
        trust_attestation: str | None = None,
        store: TaskStore | None = None,
        webhook_dispatcher: WebhookDispatcher | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.url = url
        self.version = version
        self.auth_schemes = auth_schemes or ["bearer"]
        self.capabilities = capabilities or AgentCapabilities()
        self.trust_attestation = trust_attestation
        self.store: TaskStore = store or InMemoryTaskStore()
        self.webhook_dispatcher = webhook_dispatcher or WebhookDispatcher()
        self._skills: dict[str, _RegisteredSkill] = {}

    def skill(
        self,
        *,
        id: str,
        name: str,
        description: str,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        require_idempotency: bool = False,
    ) -> Callable[[SkillHandler], SkillHandler]:
        """Register an A2A skill handler."""

        def decorator(fn: SkillHandler) -> SkillHandler:
            definition = AgentSkill(
                id=id,
                name=name,
                description=description,
                input_schema=input_schema or {},
                output_schema=output_schema or {},
            )
            self._skills[id] = _RegisteredSkill(
                definition=definition,
                handler=fn,
                require_idempotency=require_idempotency,
            )
            return fn

        return decorator

    def agent_card(self) -> AgentCard:
        """Build the current Agent Card from registered skills."""
        return AgentCard(
            name=self.name,
            description=self.description,
            url=self.url,
            version=self.version,
            capabilities=self.capabilities,
            authentication=AgentAuthentication(schemes=list(self.auth_schemes)),
            skills=[reg.definition for reg in self._skills.values()],
            trust_attestation=self.trust_attestation,
        )

    def _transition(
        self, task: TaskRecord, to_state: TaskState, *, reason: str | None = None
    ) -> TaskRecord:
        allowed = ALLOWED_TRANSITIONS.get(task.state, set())
        if to_state not in allowed:
            raise InvalidStateTransitionError(
                f"Cannot transition task {task.task_id!r} from {task.state.value!r} "
                f"to {to_state.value!r}"
            )
        now = datetime.now(UTC)
        task.history.append(
            TaskTransition(
                from_state=task.state,
                to_state=to_state,
                timestamp=now,
                reason=reason,
            )
        )
        task.state = to_state
        task.updated_at = now
        return self.store.update(task)

    async def _execute_skill(
        self, reg: _RegisteredSkill, envelope: TaskEnvelope, task: TaskRecord
    ) -> TaskRecord:
        try:
            result = reg.handler(envelope, task)
            if inspect.isawaitable(result):
                result = await result

            if isinstance(result, InputRequired):
                task.prompt = result.prompt
                task.output = result.metadata or None
                task = self._transition(
                    task, TaskState.INPUT_REQUIRED, reason="Skill requested caller input"
                )
            elif isinstance(result, dict):
                task.output = result
                task.prompt = None
                task = self._transition(task, TaskState.COMPLETED)
            else:
                raise TypeError(
                    f"Skill handler must return dict or InputRequired, got {type(result).__name__}"
                )
        except Exception as exc:
            task.error = str(exc)
            task = self._transition(task, TaskState.FAILED, reason=str(exc))

        await self.webhook_dispatcher.dispatch(task)
        return task

    async def submit_task(self, envelope: TaskEnvelope) -> TaskRecord:
        """Validate, deduplicate, and execute a submitted A2A task."""
        reg = self._skills.get(envelope.skill_id)
        if reg is None:
            raise UnknownSkillError(f"Unknown A2A skill: {envelope.skill_id!r}")

        if reg.require_idempotency and not envelope.idempotency_key:
            raise IdempotencyRequiredError(
                f"Skill {envelope.skill_id!r} requires an idempotency_key"
            )

        fp = envelope_fingerprint(
            caller_agent_id=envelope.caller_agent_id,
            skill_id=envelope.skill_id,
            input_data=envelope.input,
            max_budget=envelope.max_budget,
        )
        if envelope.idempotency_key is not None:
            existing = self.store.get_by_idempotency_key(
                envelope.idempotency_key, fingerprint=fp
            )
            if existing is not None:
                return existing

        now = datetime.now(UTC)
        task = TaskRecord(
            task_id=envelope.task_id,
            context_id=envelope.context_id,
            caller_agent_id=envelope.caller_agent_id,
            skill_id=envelope.skill_id,
            state=TaskState.SUBMITTED,
            input=dict(envelope.input),
            max_budget=envelope.max_budget,
            trust_attestation=envelope.trust_attestation,
            idempotency_key=envelope.idempotency_key,
            webhook_url=envelope.webhook_url,
            history=[
                TaskTransition(
                    from_state=None,
                    to_state=TaskState.SUBMITTED,
                    timestamp=now,
                    reason="Task submitted",
                )
            ],
            created_at=now,
            updated_at=now,
        )
        task = self.store.create(task, fingerprint=fp)
        task = self._transition(task, TaskState.WORKING, reason="Execution started")
        return await self._execute_skill(reg, envelope, task)

    def get_task(self, task_id: str) -> TaskRecord:
        """Retrieve a task record by task_id."""
        return self.store.get(task_id)

    async def cancel_task(self, task_id: str, reason: str | None = None) -> TaskRecord:
        """Cancel a non-terminal task."""
        task = self.store.get(task_id)
        task = self._transition(
            task, TaskState.CANCELED, reason=reason or "Canceled by caller"
        )
        await self.webhook_dispatcher.dispatch(task)
        return task

    async def provide_input(self, task_id: str, input_data: dict[str, Any]) -> TaskRecord:
        """Resume a task in input-required state with caller-supplied input."""
        task = self.store.get(task_id)
        if task.state != TaskState.INPUT_REQUIRED:
            raise InvalidStateTransitionError(
                f"Task {task_id!r} is in state {task.state.value!r}, expected 'input-required'"
            )
        reg = self._skills.get(task.skill_id)
        if reg is None:
            raise UnknownSkillError(f"Unknown A2A skill: {task.skill_id!r}")

        merged_input = {**task.input, **input_data}
        task.input = merged_input
        task = self._transition(task, TaskState.WORKING, reason="Input received")

        envelope = TaskEnvelope(
            task_id=task.task_id,
            context_id=task.context_id,
            caller_agent_id=task.caller_agent_id,
            skill_id=task.skill_id,
            input=merged_input,
            max_budget=task.max_budget,
            trust_attestation=task.trust_attestation,
            idempotency_key=task.idempotency_key,
            webhook_url=task.webhook_url,
        )
        return await self._execute_skill(reg, envelope, task)

    def create_router(self) -> APIRouter:
        """Build a FastAPI APIRouter exposing Agent Card and task endpoints."""
        router = APIRouter()

        @router.get("/.well-known/agent-card.json")
        async def get_agent_card() -> JSONResponse:
            card = self.agent_card()
            return JSONResponse(content=card.model_dump(by_alias=True, exclude_none=True))

        @router.post("/a2a/tasks")
        async def post_task(envelope: TaskEnvelope) -> TaskRecord:
            try:
                return await self.submit_task(envelope)
            except UnknownSkillError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except IdempotencyRequiredError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except IdempotencyConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @router.get("/a2a/tasks/{task_id}")
        async def get_task_endpoint(task_id: str) -> TaskRecord:
            try:
                return self.get_task(task_id)
            except TaskNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

        @router.post("/a2a/tasks/{task_id}/cancel")
        async def cancel_task_endpoint(
            task_id: str, body: TaskCancelRequest | None = None
        ) -> TaskRecord:
            try:
                return await self.cancel_task(
                    task_id, reason=body.reason if body is not None else None
                )
            except TaskNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except InvalidStateTransitionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @router.post("/a2a/tasks/{task_id}/input")
        async def provide_input_endpoint(
            task_id: str, body: TaskInputSubmission
        ) -> TaskRecord:
            try:
                return await self.provide_input(task_id, body.input)
            except TaskNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except InvalidStateTransitionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        return router
