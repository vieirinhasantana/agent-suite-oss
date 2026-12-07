"""Pure A2A task lifecycle engine, async execution, and bounded/deduplicated SSE."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from core_a2a.domain.exceptions import (
    IdempotencyRequiredError,
    InvalidStateTransitionError,
    UnknownSkillError,
)
from core_a2a.domain.models import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    AgentAuthentication,
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    InputRequired,
    TaskEnvelope,
    TaskRecord,
    TaskState,
    TaskTransition,
    envelope_fingerprint,
)
from core_a2a.domain.ports import AsyncTaskStore, TaskStore, TaskWebhookDispatcher

SkillHandler = Callable[
    [TaskEnvelope, TaskRecord],
    dict[str, Any] | InputRequired | Awaitable[dict[str, Any] | InputRequired],
]

_SSE_QUEUE_MAXSIZE = 64


@dataclass(slots=True)
class _RegisteredSkill:
    definition: AgentSkill
    handler: SkillHandler
    require_idempotency: bool


def _event_marker(record: TaskRecord) -> tuple[TaskState, int, datetime]:
    return (record.state, len(record.history), record.updated_at)


class A2ATaskEngine:
    """Manages an Agent Card, skill handlers, sync/async execution, and SSE streams."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        url: str,
        store: TaskStore | AsyncTaskStore,
        webhook_dispatcher: TaskWebhookDispatcher,
        version: str = "0.1.0",
        auth_schemes: list[str] | None = None,
        capabilities: AgentCapabilities | None = None,
        trust_attestation: str | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.url = url
        self.version = version
        self.auth_schemes = auth_schemes or ["bearer"]
        self.capabilities = capabilities or AgentCapabilities()
        self.trust_attestation = trust_attestation
        self.store = store
        self.webhook_dispatcher = webhook_dispatcher
        self._skills: dict[str, _RegisteredSkill] = {}
        self._subscribers: dict[str, list[asyncio.Queue[TaskRecord]]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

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
                inputSchema=input_schema or {},
                outputSchema=output_schema or {},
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

    async def _store_create(
        self, record: TaskRecord, *, fingerprint: str | None = None
    ) -> TaskRecord:
        if isinstance(self.store, AsyncTaskStore):
            return await self.store.create(record, fingerprint=fingerprint)
        return await asyncio.to_thread(self.store.create, record, fingerprint=fingerprint)

    async def _store_get(self, task_id: str) -> TaskRecord:
        if isinstance(self.store, AsyncTaskStore):
            return await self.store.get(task_id)
        return await asyncio.to_thread(self.store.get, task_id)

    async def _store_get_by_idem(
        self, key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None:
        if isinstance(self.store, AsyncTaskStore):
            return await self.store.get_by_idempotency_key(key, fingerprint=fingerprint)
        return await asyncio.to_thread(
            self.store.get_by_idempotency_key, key, fingerprint=fingerprint
        )

    async def _store_update(self, task: TaskRecord) -> TaskRecord:
        if isinstance(self.store, AsyncTaskStore):
            return await self.store.update(task)
        return await asyncio.to_thread(self.store.update, task)

    def _notify_subscribers(self, task: TaskRecord) -> None:
        queues = self._subscribers.get(task.task_id)
        if not queues:
            return
        snapshot = task.model_copy(deep=True)
        for q in list(queues):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(snapshot)

    async def _transition_async(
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
        updated = await self._store_update(task)
        self._notify_subscribers(updated)
        return updated

    async def _invoke_skill_handler(
        self, handler: SkillHandler, envelope: TaskEnvelope, task: TaskRecord
    ) -> dict[str, Any] | InputRequired:
        if inspect.iscoroutinefunction(handler):
            return await handler(envelope, task)  # type: ignore[no-any-return]
        result = await asyncio.to_thread(handler, envelope, task)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _execute_skill(
        self, reg: _RegisteredSkill, envelope: TaskEnvelope, task: TaskRecord
    ) -> TaskRecord:
        try:
            result = await self._invoke_skill_handler(reg.handler, envelope, task)

            if isinstance(result, InputRequired):
                task.prompt = result.prompt
                task.output = result.metadata or None
                task = await self._transition_async(
                    task, TaskState.INPUT_REQUIRED, reason="Skill requested caller input"
                )
            elif isinstance(result, dict):
                task.output = result
                task.prompt = None
                task = await self._transition_async(task, TaskState.COMPLETED)
            else:
                raise TypeError(
                    f"Skill handler must return dict or InputRequired, got {type(result).__name__}"
                )
        except Exception as exc:
            task.error = str(exc)
            task = await self._transition_async(task, TaskState.FAILED, reason=str(exc))

        await self.webhook_dispatcher.dispatch(task)
        return task

    async def _prepare_submission_async(
        self, envelope: TaskEnvelope
    ) -> tuple[_RegisteredSkill, TaskRecord | None, str]:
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
            existing = await self._store_get_by_idem(envelope.idempotency_key, fingerprint=fp)
            if existing is not None:
                return reg, existing, fp

        now = datetime.now(UTC)
        record = TaskRecord(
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
        created = await self._store_create(record, fingerprint=fp)
        if created.task_id != record.task_id:
            return reg, created, fp
        self._notify_subscribers(created)
        return reg, None, fp

    async def _run_created_task(
        self, reg: _RegisteredSkill, envelope: TaskEnvelope, task_id: str
    ) -> TaskRecord:
        task = await self._store_get(task_id)
        task = await self._transition_async(
            task, TaskState.WORKING, reason="Execution started"
        )
        return await self._execute_skill(reg, envelope, task)

    async def submit_task(self, envelope: TaskEnvelope) -> TaskRecord:
        """Validate, deduplicate, and execute a submitted A2A task synchronously."""
        reg, existing, _ = await self._prepare_submission_async(envelope)
        if existing is not None:
            return existing
        return await self._run_created_task(reg, envelope, envelope.task_id)

    async def submit_task_async(self, envelope: TaskEnvelope) -> TaskRecord:
        """Accept a task immediately in SUBMITTED state and run skill execution in background."""
        reg, existing, _ = await self._prepare_submission_async(envelope)
        if existing is not None:
            return existing

        submitted = await self._store_get(envelope.task_id)
        bg = asyncio.create_task(self._run_created_task(reg, envelope, submitted.task_id))
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)
        return submitted

    async def wait_for_background_tasks(self) -> None:
        """Await all pending async background task executions."""
        while self._background_tasks:
            pending = list(self._background_tasks)
            await asyncio.gather(*pending, return_exceptions=True)

    async def aclose(self) -> None:
        """Drain background tasks and close webhook dispatcher and task store."""
        await self.wait_for_background_tasks()
        dispatcher_aclose = getattr(self.webhook_dispatcher, "aclose", None)
        if callable(dispatcher_aclose):
            res = dispatcher_aclose()
            if inspect.isawaitable(res):
                await res
        if isinstance(self.store, AsyncTaskStore):
            await self.store.aclose()
        else:
            store_close = getattr(self.store, "close", None)
            if callable(store_close):
                await asyncio.to_thread(store_close)

    async def subscribe(self, task_id: str) -> AsyncIterator[TaskRecord]:
        """Yield deduplicated task snapshots until terminal or input-required."""
        snapshot = await self._store_get(task_id)
        last_marker = _event_marker(snapshot)
        yield snapshot
        if snapshot.state in TERMINAL_STATES or snapshot.state == TaskState.INPUT_REQUIRED:
            return

        queue: asyncio.Queue[TaskRecord] = asyncio.Queue(maxsize=_SSE_QUEUE_MAXSIZE)
        self._subscribers.setdefault(task_id, []).append(queue)
        try:
            latest = await self._store_get(task_id)
            latest_marker = _event_marker(latest)
            if latest_marker != last_marker:
                last_marker = latest_marker
                yield latest
                if latest.state in TERMINAL_STATES or latest.state == TaskState.INPUT_REQUIRED:
                    return
            while True:
                event = await queue.get()
                marker = _event_marker(event)
                if marker == last_marker:
                    continue
                last_marker = marker
                yield event
                if event.state in TERMINAL_STATES or event.state == TaskState.INPUT_REQUIRED:
                    return
        finally:
            listeners = self._subscribers.get(task_id)
            if listeners and queue in listeners:
                listeners.remove(queue)
                if not listeners:
                    self._subscribers.pop(task_id, None)

    def get_task(self, task_id: str) -> TaskRecord:
        """Retrieve a task record synchronously (for sync TaskStore backends only)."""
        if isinstance(self.store, AsyncTaskStore):
            raise RuntimeError("Use await engine.get_task_async(...) with AsyncTaskStore")
        return self.store.get(task_id)

    async def get_task_async(self, task_id: str) -> TaskRecord:
        """Retrieve a task record asynchronously (supports both sync and async stores)."""
        return await self._store_get(task_id)

    async def cancel_task(self, task_id: str, reason: str | None = None) -> TaskRecord:
        """Cancel a non-terminal task."""
        task = await self._store_get(task_id)
        task = await self._transition_async(
            task, TaskState.CANCELED, reason=reason or "Canceled by caller"
        )
        await self.webhook_dispatcher.dispatch(task)
        return task

    async def provide_input(self, task_id: str, input_data: dict[str, Any]) -> TaskRecord:
        """Resume a task in input-required state with caller-supplied input."""
        task = await self._store_get(task_id)
        if task.state != TaskState.INPUT_REQUIRED:
            raise InvalidStateTransitionError(
                f"Task {task_id!r} is in state {task.state.value!r}, expected 'input-required'"
            )
        reg = self._skills.get(task.skill_id)
        if reg is None:
            raise UnknownSkillError(f"Unknown A2A skill: {task.skill_id!r}")

        merged_input = {**task.input, **input_data}
        task.input = merged_input
        task = await self._transition_async(task, TaskState.WORKING, reason="Input received")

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
