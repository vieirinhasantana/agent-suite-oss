"""Thread-safe PostgreSQL A2A task store and plug-and-play task store factory."""

from __future__ import annotations

import importlib
import threading
from pathlib import Path
from typing import Any

from core_a2a.domain.exceptions import IdempotencyConflictError, TaskNotFoundError
from core_a2a.domain.models import TaskRecord
from core_a2a.domain.ports import TaskStore
from core_a2a.infrastructure.memory_store import InMemoryTaskStore
from core_a2a.infrastructure.sqlite_store import SQLiteTaskStore

_POSTGRES_PREFIXES = ("postgresql://", "postgres://", "postgresql+psycopg://")


def _is_postgres_dsn(dsn: str | Path) -> bool:
    return str(dsn).strip().lower().startswith(_POSTGRES_PREFIXES)


def _normalize_sqlite_path(dsn: str | Path) -> str:
    text = str(dsn).strip()
    lower = text.lower()
    if lower == "sqlite:///:memory:":
        return ":memory:"
    if lower.startswith("sqlite:///"):
        return text[len("sqlite:///") :]
    return text


def _normalize_pg_dsn(dsn: str) -> str:
    stripped = dsn.strip()
    lower = stripped.lower()
    if lower.startswith("postgresql+psycopg://"):
        return f"postgresql://{stripped[len('postgresql+psycopg://') :]}"
    if lower.startswith("postgres://"):
        return f"postgresql://{stripped[len('postgres://') :]}"
    return stripped


def _connect_postgres(dsn: str) -> Any:
    pg_dsn = _normalize_pg_dsn(dsn)
    try:
        psycopg = importlib.import_module("psycopg")
        rows = importlib.import_module("psycopg.rows")
        return psycopg.connect(pg_dsn, row_factory=rows.dict_row, autocommit=True)
    except ImportError:
        pass
    try:
        psycopg2 = importlib.import_module("psycopg2")
        extras = importlib.import_module("psycopg2.extras")
        conn = psycopg2.connect(pg_dsn, cursor_factory=extras.RealDictCursor)
        conn.autocommit = True
        return conn
    except ImportError as exc:
        raise ImportError(
            "PostgreSQL backend requested, but neither 'psycopg' nor 'psycopg2' is installed. "
            "Install PostgreSQL support via `pip install 'agent-suite-oss[postgres]'`."
        ) from exc


class PostgresTaskStore:
    """Thread-safe PostgreSQL-backed A2A task store with transition history persistence."""

    def __init__(self, dsn: str = "", *, conn: Any | None = None) -> None:
        if conn is None and not dsn:
            raise ValueError("Provide a PostgreSQL DSN or an explicit DB-API connection")
        self._dsn = dsn
        self._lock = threading.RLock()
        self._conn = conn if conn is not None else _connect_postgres(dsn)
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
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
            with self._conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO a2a_tasks (
                        task_id, idempotency_key, fingerprint, record_json, updated_at
                    ) VALUES (%s, %s, %s, %s, %s)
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
        with self._lock, self._conn.cursor() as cur:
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
        with self._lock, self._conn.cursor() as cur:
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
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "UPDATE a2a_tasks SET record_json = %s, updated_at = %s WHERE task_id = %s",
                (task.model_dump_json(), task.updated_at.isoformat(), task.task_id),
            )
            if cur.rowcount == 0:
                raise TaskNotFoundError(f"Task {task.task_id!r} not found")
            return task.model_copy(deep=True)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def create_task_store(dsn: str | Path | None = None) -> TaskStore:
    """Create InMemoryTaskStore (None), PostgresTaskStore, or SQLiteTaskStore from a DSN."""
    if dsn is None:
        return InMemoryTaskStore()
    if _is_postgres_dsn(dsn):
        return PostgresTaskStore(str(dsn))
    return SQLiteTaskStore(_normalize_sqlite_path(dsn))
