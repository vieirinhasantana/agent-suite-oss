"""Domain ports (sync and native async interfaces) for A2A task storage, webhooks & auth."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from core_a2a.domain.models import TaskRecord


@runtime_checkable
class TaskStore(Protocol):
    """Storage protocol for A2A task records."""

    def create(self, task: TaskRecord, *, fingerprint: str | None = None) -> TaskRecord: ...

    def get(self, task_id: str) -> TaskRecord: ...

    def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None: ...

    def update(self, task: TaskRecord) -> TaskRecord: ...


@runtime_checkable
class AsyncTaskStore(Protocol):
    """Native async storage protocol for A2A task records."""

    async def create(
        self, task: TaskRecord, *, fingerprint: str | None = None
    ) -> TaskRecord: ...

    async def get(self, task_id: str) -> TaskRecord: ...

    async def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None: ...

    async def update(self, task: TaskRecord) -> TaskRecord: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class TaskWebhookDispatcher(Protocol):
    """Port for outbound webhook notifications when A2A task state updates."""

    async def dispatch(self, task: TaskRecord) -> bool: ...


@runtime_checkable
class A2ATokenVerifier(Protocol):
    """Async Bearer token verifier returning the verified caller_agent_id or None."""

    async def verify_token(self, token: str) -> str | None: ...
