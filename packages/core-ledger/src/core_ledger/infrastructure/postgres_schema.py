"""PostgreSQL DDL (BIGINT micro-units) and statement execution helpers for core-ledger."""

from __future__ import annotations

from typing import Any

from core_ledger.infrastructure.migrations import Migration, apply_postgres_migrations

POSTGRES_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        amount_micros BIGINT NOT NULL,
        currency TEXT NOT NULL,
        status TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        request_fingerprint TEXT NOT NULL,
        task_id TEXT,
        merchant TEXT,
        mandate_hash TEXT,
        expires_at TEXT,
        expires_at_epoch_us BIGINT,
        created_day_utc TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reservations_agent_currency_day
        ON reservations (agent_id, currency, created_day_utc, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        reservation_id TEXT,
        mandate_id TEXT,
        mandate_hash TEXT,
        task_id TEXT,
        protocol TEXT NOT NULL,
        merchant TEXT NOT NULL,
        amount_micros BIGINT NOT NULL,
        currency TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        request_fingerprint TEXT NOT NULL,
        receipt_url TEXT,
        receipt_hash TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        created_day_utc TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_transactions_agent_currency_day
        ON transactions (agent_id, currency, created_day_utc)
    """,
)

POSTGRES_LEDGER_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_ledger_schema",
        statements=POSTGRES_SCHEMA_STATEMENTS,
    ),
)


def init_postgres_schema(conn: Any) -> None:
    """Create ledger tables and indexes idempotently in PostgreSQL via migrations."""
    apply_postgres_migrations(conn, POSTGRES_LEDGER_MIGRATIONS, scope="core_ledger")


def pg_fetchone(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
    """Execute a SQL statement and return one dict-like row."""
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def pg_fetchall(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    """Execute a SQL statement and return all dict-like rows."""
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return list(cur.fetchall())


def pg_execute(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> None:
    """Execute a parameterized PostgreSQL statement."""
    with conn.cursor() as cur:
        cur.execute(sql, params)


def pg_execute_rowcount(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> int:
    """Execute a parameterized PostgreSQL statement and return affected row count."""
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return int(cur.rowcount or 0)
