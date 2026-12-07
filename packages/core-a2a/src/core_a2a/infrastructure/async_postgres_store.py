"""Native async PostgreSQL A2A task store using AsyncPostgresConnectionPool."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any

from core_ledger.infrastructure.async_postgres import (
    AsyncPostgresConnectionPool,
    apply_async_postgres_migrations,
    create_async_postgres_pool,
)

from core_a2a.domain.exceptions import IdempotencyConflictError, TaskNotFoundError
from core_a2a.domain.models import TaskRecord
from core_a2a.infrastructure.postgres_store import _A2A_POSTGRES_MIGRATIONS


class AsyncPostgresTaskStore:
    """Non-blocking native async PostgreSQL store implementing AsyncTaskStore."""

    def __init__(
        self,
        dsn: str = "",
        *,
        conn: Any | None = None,
        pool: AsyncPostgresConnectionPool | None = None,
    ) -> None:
        if conn is None and pool is None and not dsn:
            raise ValueError("Provide a PostgreSQL DSN, pool, or explicit async connection")
        self._dsn = dsn
        self._direct_conn = conn
        self._direct_lock = asyncio.Lock()
        self._pool = (
            pool
            if pool is not None
            else (create_async_postgres_pool(dsn) if conn is None else None)
        )
        self._owns_pool = conn is None and pool is None
        self._init_lock = asyncio.Lock()
        self._initialized = False

    async def initialize(self) -> None:
        """Open pool and apply A2A task table migrations once idempotently."""
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            if self._owns_pool and self._pool is not None:
                await self._pool.open()
            async with self._borrow_conn() as conn:
                await apply_async_postgres_migrations(
                    conn, _A2A_POSTGRES_MIGRATIONS, scope="core_a2a"
                )
            self._initialized = True

    async def __aenter__(self) -> AsyncPostgresTaskStore:
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    @asynccontextmanager
    async def _borrow_conn(self) -> AsyncIterator[Any]:
        if self._direct_conn is not None:
            async with self._direct_lock:
                yield self._direct_conn
            return
        assert self._pool is not None
        async with self._pool.connection() as pooled:
            yield pooled

    async def create(self, task: TaskRecord, *, fingerprint: str | None = None) -> TaskRecord:
        await self.initialize()
        async with self._borrow_conn() as conn, conn.cursor() as cur:
            await cur.execute(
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
            existing = await self.get_by_idempotency_key(
                task.idempotency_key, fingerprint=fingerprint
            )
            if existing is not None:
                return existing
        return task.model_copy(deep=True)

    async def get(self, task_id: str) -> TaskRecord:
        await self.initialize()
        async with self._borrow_conn() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT record_json FROM a2a_tasks WHERE task_id = %s",
                (task_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise TaskNotFoundError(f"Task {task_id!r} not found")
            return TaskRecord.model_validate_json(row["record_json"])

    async def get_by_idempotency_key(
        self, idempotency_key: str, *, fingerprint: str | None = None
    ) -> TaskRecord | None:
        await self.initialize()
        async with self._borrow_conn() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT record_json, fingerprint FROM a2a_tasks WHERE idempotency_key = %s",
                (idempotency_key,),
            )
            row = await cur.fetchone()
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

    async def update(self, task: TaskRecord) -> TaskRecord:
        await self.initialize()
        async with self._borrow_conn() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE a2a_tasks SET record_json = %s, updated_at = %s WHERE task_id = %s",
                (task.model_dump_json(), task.updated_at.isoformat(), task.task_id),
            )
            if cur.rowcount == 0:
                raise TaskNotFoundError(f"Task {task.task_id!r} not found")
            return task.model_copy(deep=True)

    async def aclose(self) -> None:
        if self._direct_conn is not None:
            await self._direct_conn.close()
        elif self._owns_pool and self._pool is not None:
            await self._pool.aclose()
