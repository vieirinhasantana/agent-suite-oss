"""Idempotent versioned schema migrations for SQLite and PostgreSQL backends."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


def _supports_pg_advisory_lock(conn: Any) -> bool:
    return type(conn).__module__.startswith(("psycopg", "pg8000")) or bool(
        getattr(conn, "supports_advisory_lock", False)
    )


@contextmanager
def _pg_ddl_lock(conn: Any, lock_key: str) -> Iterator[None]:
    if not _supports_pg_advisory_lock(conn):
        yield
        return
    autocommit = bool(getattr(conn, "autocommit", True))
    if autocommit:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (lock_key,))
        try:
            yield
        finally:
            with contextlib.suppress(Exception), conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock_key,))
        return
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))
    yield


@dataclass(frozen=True, slots=True)
class Migration:
    """Versioned SQL DDL migration step."""

    version: int
    name: str
    statements: tuple[str, ...]


def apply_sqlite_migrations(
    conn: sqlite3.Connection,
    migrations: Sequence[Migration],
    *,
    scope: str = "default",
) -> list[int]:
    """Apply pending migrations idempotently to a SQLite connection and return applied versions."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_suite_schema_migrations (
            scope TEXT NOT NULL,
            version INTEGER NOT NULL,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            PRIMARY KEY (scope, version)
        )
        """
    )
    rows = conn.execute(
        "SELECT version FROM agent_suite_schema_migrations WHERE scope = ?",
        (scope,),
    ).fetchall()
    existing = {int(row[0] if isinstance(row, tuple) else row["version"]) for row in rows}
    applied: list[int] = []
    for mig in sorted(migrations, key=lambda m: m.version):
        if mig.version in existing:
            continue
        for stmt in mig.statements:
            conn.executescript(stmt)
        conn.execute(
            "INSERT OR IGNORE INTO agent_suite_schema_migrations "
            "(scope, version, name, applied_at) VALUES (?, ?, ?, ?)",
            (scope, mig.version, mig.name, datetime.now(UTC).isoformat()),
        )
        applied.append(mig.version)
    return applied


def apply_postgres_migrations(
    conn: Any,
    migrations: Sequence[Migration],
    *,
    scope: str = "default",
) -> list[int]:
    """Apply pending migrations idempotently to a PostgreSQL connection."""
    with _pg_ddl_lock(conn, "agent_suite:ddl:schema_migrations"), conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_suite_schema_migrations (
                scope TEXT NOT NULL,
                version INTEGER NOT NULL,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                PRIMARY KEY (scope, version)
            )
            """
        )
        cur.execute(
            "SELECT version FROM agent_suite_schema_migrations WHERE scope = %s",
            (scope,),
        )
        rows = cur.fetchall()
        existing = {int(row["version"] if isinstance(row, dict) else row[0]) for row in rows}
        applied: list[int] = []
        for mig in sorted(migrations, key=lambda m: m.version):
            if mig.version in existing:
                continue
            for stmt in mig.statements:
                cur.execute(stmt)
            cur.execute(
                "INSERT INTO agent_suite_schema_migrations (scope, version, name, applied_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (scope, version) DO NOTHING",
                (scope, mig.version, mig.name, datetime.now(UTC).isoformat()),
            )
            applied.append(mig.version)
        return applied
