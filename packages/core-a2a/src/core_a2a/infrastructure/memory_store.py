"""Thread-safe in-memory task store for core-a2a."""

from __future__ import annotations

import threading

from core_a2a.domain.exceptions import IdempotencyConflictError, TaskNotFoundError
from core_a2a.domain.models import TaskRecord


class InMemoryTaskStore:
    """Thread-safe in-memory task store."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, TaskRecord] = {}
        self._idem_index: dict[str, tuple[str, str | None]] = {}

    def create(self, task: TaskRecord, *, fingerprint: str | None = None) -> TaskRecord:
        with self._lock:
            if task.idempotency_key is not None:
                existing = self.get_by_idempotency_key(
                    task.idempotency_key, fingerprint=fingerprint
                )
                if existing is not None:
                    return existing
                self._idem_index[task.idempotency_key] = (task.task_id, fingerprint)
            stored = task.model_copy(deep=True)
            self._tasks[stored.task_id] = stored
            return stored.model_copy(deep=True)

    def get(self, task_id: str) -> TaskRecord:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise TaskNotFoundError(f"Task {task_id!r} not found")
            return task.model_copy(deep=True)

    def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None:
        with self._lock:
            entry = self._idem_index.get(idempotency_key)
            if entry is None:
                return None
            task_id, stored_fp = entry
            if fingerprint is not None and stored_fp is not None and stored_fp != fingerprint:
                raise IdempotencyConflictError(
                    f"Idempotency key {idempotency_key!r} reused with different payload"
                )
            return self._tasks[task_id].model_copy(deep=True)

    def update(self, task: TaskRecord) -> TaskRecord:
        with self._lock:
            if task.task_id not in self._tasks:
                raise TaskNotFoundError(f"Task {task.task_id!r} not found")
            stored = task.model_copy(deep=True)
            self._tasks[stored.task_id] = stored
            return stored.model_copy(deep=True)
