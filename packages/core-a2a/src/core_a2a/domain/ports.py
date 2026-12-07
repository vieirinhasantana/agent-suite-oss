"""Domain ports (interfaces) for A2A task storage and webhook dispatch."""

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
class TaskWebhookDispatcher(Protocol):
    """Port for outbound webhook notifications when A2A task state updates."""

    async def dispatch(self, task: TaskRecord) -> bool: ...
