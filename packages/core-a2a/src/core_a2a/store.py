"""In-memory and SQLite task stores for core-a2a."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Protocol, runtime_checkable

from core_a2a.models import (
    IdempotencyConflictError,
    TaskNotFoundError,
    TaskRecord,
)


def envelope_fingerprint(
    *,
    caller_agent_id: str,
    skill_id: str,
    input_data: dict[str, object],
    max_budget: str | None,
) -> str:
    """Compute a deterministic fingerprint for idempotency conflict detection."""
    payload = json.dumps(
        {
            "caller_agent_id": caller_agent_id,
            "skill_id": skill_id,
            "input": input_data,
            "max_budget": max_budget,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@runtime_checkable
class TaskStore(Protocol):
    """Storage protocol for A2A task records."""

    def create(self, task: TaskRecord, *, fingerprint: str | None = None) -> TaskRecord: ...

    def get(self, task_id: str) -> TaskRecord: ...

    def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None: ...

    def update(self, task: TaskRecord) -> TaskRecord: ...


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


class SQLiteTaskStore:
    """Thread-safe SQLite-backed task store with transition history persistence."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self._db_path,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS a2a_tasks (
                    task_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    fingerprint TEXT,
                    record_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def create(self, task: TaskRecord, *, fingerprint: str | None = None) -> TaskRecord:
        with self._lock:
            if task.idempotency_key is not None:
                existing = self.get_by_idempotency_key(
                    task.idempotency_key, fingerprint=fingerprint
                )
                if existing is not None:
                    return existing
            self._conn.execute(
                """
                INSERT INTO a2a_tasks (
                    task_id, idempotency_key, fingerprint, record_json, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    task.task_id,
                    task.idempotency_key,
                    fingerprint,
                    task.model_dump_json(),
                    task.updated_at.isoformat(),
                ),
            )
            return task.model_copy(deep=True)

    def get(self, task_id: str) -> TaskRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT record_json FROM a2a_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"Task {task_id!r} not found")
            return TaskRecord.model_validate_json(row["record_json"])

    def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT record_json, fingerprint FROM a2a_tasks WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            if (
                fingerprint is not None
                and row["fingerprint"] is not None
                and row["fingerprint"] != fingerprint
            ):
                raise IdempotencyConflictError(
                    f"Idempotency key {idempotency_key!r} reused with different payload"
                )
            return TaskRecord.model_validate_json(row["record_json"])

    def update(self, task: TaskRecord) -> TaskRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE a2a_tasks SET record_json = ?, updated_at = ? WHERE task_id = ?",
                (task.model_dump_json(), task.updated_at.isoformat(), task.task_id),
            )
            if cur.rowcount == 0:
                raise TaskNotFoundError(f"Task {task.task_id!r} not found")
            return task.model_copy(deep=True)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
