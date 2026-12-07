"""Unit tests for PostgresTaskStore and create_task_store factory."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

import pytest
from core_a2a import (
    IdempotencyConflictError,
    InMemoryTaskStore,
    PostgresTaskStore,
    SQLiteTaskStore,
    TaskNotFoundError,
    TaskRecord,
    TaskState,
    create_task_store,
    uuid7,
)


class _FakePgCursor:
    def __init__(self, sqlite_conn: sqlite3.Connection) -> None:
        self._conn = sqlite_conn
        self._cur: sqlite3.Cursor | None = None
        self.rowcount = 0

    def __enter__(self) -> _FakePgCursor:
        return self

    def __exit__(self, *args: object) -> None:
        if self._cur is not None:
            self._cur.close()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._cur = self._conn.execute(sql.replace("%s", "?"), params)
        self.rowcount = self._cur.rowcount

    def fetchone(self) -> dict[str, Any] | None:
        if self._cur is None:
            return None
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self) -> list[dict[str, Any]]:
        if self._cur is None:
            return []
        return [dict(r) for r in self._cur.fetchall()]


class _FakePgConnection:
    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self._sqlite.row_factory = sqlite3.Row

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(self._sqlite)

    def close(self) -> None:
        self._sqlite.close()


def test_create_task_store_routing() -> None:
    assert isinstance(create_task_store(None), InMemoryTaskStore)
    sqlite_store = create_task_store("sqlite:///:memory:")
    assert isinstance(sqlite_store, SQLiteTaskStore)
    sqlite_store.close()


def test_postgres_task_store_crud_and_idempotency() -> None:
    store = PostgresTaskStore(conn=_FakePgConnection())
    now = datetime.now(UTC)
    task = TaskRecord(
        task_id=uuid7(),
        context_id=uuid7(),
        caller_agent_id="agent-pg",
        skill_id="check-policy",
        state=TaskState.SUBMITTED,
        input={"amount": "10.00"},
        idempotency_key="task-pg-1",
        created_at=now,
        updated_at=now,
    )

    created = store.create(task, fingerprint="fp-1")
    assert created.task_id == task.task_id
    assert store.get(task.task_id).caller_agent_id == "agent-pg"

    replay = store.get_by_idempotency_key("task-pg-1", fingerprint="fp-1")
    assert replay is not None and replay.task_id == task.task_id

    with pytest.raises(IdempotencyConflictError):
        store.get_by_idempotency_key("task-pg-1", fingerprint="fp-different")

    task.state = TaskState.COMPLETED
    task.output = {"ok": True}
    updated = store.update(task)
    assert updated.state == TaskState.COMPLETED

    with pytest.raises(TaskNotFoundError):
        store.get("missing-task")
    store.close()



class _FakeAsyncTaskCursor:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cur: sqlite3.Cursor | None = None
        self.rowcount = 0

    async def __aenter__(self) -> _FakeAsyncTaskCursor:
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._cur is not None:
            self._cur.close()

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        import re

        translated = sql.replace("%s", "?")
        translated = re.sub(
            r"INSERT INTO a2a_tasks\b", "INSERT OR IGNORE INTO a2a_tasks", translated
        )
        translated = translated.replace("ON CONFLICT(idempotency_key) DO NOTHING", "")
        self._cur = self._conn.execute(translated, params)
        self.rowcount = self._cur.rowcount

    async def fetchone(self) -> dict[str, Any] | None:
        if self._cur is None:
            return None
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self) -> list[dict[str, Any]]:
        if self._cur is None:
            return []
        return [dict(r) for r in self._cur.fetchall()]


class _FakeAsyncTaskConn:
    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(
            ":memory:", isolation_level=None, check_same_thread=False
        )
        self._sqlite.row_factory = sqlite3.Row

    def cursor(self) -> _FakeAsyncTaskCursor:
        return _FakeAsyncTaskCursor(self._sqlite)

    async def close(self) -> None:
        self._sqlite.close()


async def test_async_postgres_task_store_atomic_idempotency_and_a2a_integration() -> None:
    from core_a2a import A2AServer, AsyncPostgresTaskStore, AsyncTaskStore, TaskEnvelope

    store = AsyncPostgresTaskStore(conn=_FakeAsyncTaskConn())
    assert isinstance(store, AsyncTaskStore)
    a2a = A2AServer(
        name="AsyncStoreAgent",
        description="A2A powered by native AsyncPostgresTaskStore",
        url="https://example.local/a2a",
        store=store,
    )
    calls = 0

    @a2a.skill(id="count", name="Count", description="Counts executions", require_idempotency=True)
    async def count_skill(envelope: TaskEnvelope, task: TaskRecord) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"calls": calls}

    r1 = await a2a.submit_task(
        TaskEnvelope(caller_agent_id="a1", skill_id="count", idempotency_key="idem-async-1")
    )
    r2 = await a2a.submit_task(
        TaskEnvelope(caller_agent_id="a1", skill_id="count", idempotency_key="idem-async-1")
    )
    assert r1.task_id == r2.task_id
    assert calls == 1
    assert (await a2a.get_task_async(r1.task_id)).state == TaskState.COMPLETED
    await a2a.aclose()
