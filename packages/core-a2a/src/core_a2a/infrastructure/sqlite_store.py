"""Thread-safe SQLite task store for core-a2a."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from core_a2a.domain.exceptions import IdempotencyConflictError, TaskNotFoundError
from core_a2a.domain.models import TaskRecord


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
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO a2a_tasks (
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
            if cur.rowcount == 0 and task.idempotency_key is not None:
                existing = self.get_by_idempotency_key(
                    task.idempotency_key, fingerprint=fingerprint
                )
                if existing is not None:
                    return existing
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
