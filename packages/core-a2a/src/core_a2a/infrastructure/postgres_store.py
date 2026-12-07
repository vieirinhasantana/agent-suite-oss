"""Thread-safe PostgreSQL A2A task store with lock-free pooling and atomic idempotency."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core_ledger.infrastructure.migrations import Migration, apply_postgres_migrations
from core_ledger.infrastructure.postgres_connection import (
    PostgresConnectionPool,
    create_postgres_pool,
    is_postgres_dsn,
    normalize_sqlite_path,
)

from core_a2a.domain.exceptions import IdempotencyConflictError, TaskNotFoundError
from core_a2a.domain.models import TaskRecord
from core_a2a.domain.ports import TaskStore
from core_a2a.infrastructure.memory_store import InMemoryTaskStore
from core_a2a.infrastructure.sqlite_store import SQLiteTaskStore

_A2A_POSTGRES_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_a2a_tasks_schema",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS a2a_tasks (
                task_id TEXT PRIMARY KEY,
                idempotency_key TEXT UNIQUE,
                fingerprint TEXT,
                record_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
)


class PostgresTaskStore:
    """Thread-safe PostgreSQL-backed A2A task store with transition history persistence."""

    def __init__(
        self,
        dsn: str = "",
        *,
        conn: Any | None = None,
        pool: PostgresConnectionPool | None = None,
    ) -> None:
        if conn is None and pool is None and not dsn:
            raise ValueError("Provide a PostgreSQL DSN, pool, or an explicit DB-API connection")
        self._dsn = dsn
        self._direct_lock = threading.RLock()
        self._direct_conn = conn
        self._pool: PostgresConnectionPool | None = None
        self._owns_pool = False
        if conn is None:
            self._pool = pool if pool is not None else create_postgres_pool(dsn)
            self._owns_pool = pool is None

        with self._borrow_conn() as active:
            apply_postgres_migrations(active, _A2A_POSTGRES_MIGRATIONS, scope="core_a2a")

    @contextmanager
    def _borrow_conn(self) -> Iterator[Any]:
        if self._direct_conn is not None:
            with self._direct_lock:
                yield self._direct_conn
            return
        assert self._pool is not None
        with self._pool.connection() as pooled:
            yield pooled

    def create(self, task: TaskRecord, *, fingerprint: str | None = None) -> TaskRecord:
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO a2a_tasks (
                    task_id, idempotency_key, fingerprint, record_json, updated_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    task.task_id,
                    task.idempotency_key,
                    fingerprint,
                    task.model_dump_json(),
                    task.updated_at.isoformat(),
                ),
            )
            inserted = int(cur.rowcount or 0)
        if inserted == 0 and task.idempotency_key is not None:
            existing = self.get_by_idempotency_key(
                task.idempotency_key, fingerprint=fingerprint
            )
            if existing is not None:
                return existing
        return task.model_copy(deep=True)

    def get(self, task_id: str) -> TaskRecord:
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT record_json FROM a2a_tasks WHERE task_id = %s",
                (task_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise TaskNotFoundError(f"Task {task_id!r} not found")
            return TaskRecord.model_validate_json(row["record_json"])

    def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None:
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT record_json, fingerprint FROM a2a_tasks WHERE idempotency_key = %s",
                (idempotency_key,),
            )
            row = cur.fetchone()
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
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE a2a_tasks SET record_json = %s, updated_at = %s WHERE task_id = %s",
                (task.model_dump_json(), task.updated_at.isoformat(), task.task_id),
            )
            if cur.rowcount == 0:
                raise TaskNotFoundError(f"Task {task.task_id!r} not found")
            return task.model_copy(deep=True)

    def close(self) -> None:
        with self._direct_lock:
            if self._direct_conn is not None:
                self._direct_conn.close()
            elif self._owns_pool and self._pool is not None:
                self._pool.close()


def create_task_store(dsn: str | Path | None = None) -> TaskStore:
    """Create InMemoryTaskStore (None), PostgresTaskStore, or SQLiteTaskStore from a DSN."""
    if dsn is None:
        return InMemoryTaskStore()
    if is_postgres_dsn(dsn):
        return PostgresTaskStore(str(dsn))
    return SQLiteTaskStore(normalize_sqlite_path(dsn))
