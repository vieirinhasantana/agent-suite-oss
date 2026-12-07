"""In-memory, SQLite, and PostgreSQL challenge/replay stores for x402 payments."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core_ledger.infrastructure.migrations import Migration, apply_postgres_migrations
from core_ledger.infrastructure.postgres_connection import (
    PostgresConnectionPool,
    create_postgres_pool,
    is_postgres_dsn,
    normalize_sqlite_path,
)

from core_x402.domain.ports import X402ReplayStore


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)


class InMemoryX402ReplayStore:
    """Thread-safe in-memory x402 challenge and tx_hash/nonce replay store."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._challenges: dict[str, datetime | None] = {}
        self._used_tx_hashes: set[str] = set()
        self._used_nonces: set[str] = set()

    def issue_challenge(
        self,
        nonce: str,
        *,
        resource: str,
        amount_micros: int,
        expires_at: datetime | None = None,
    ) -> None:
        _ = resource, amount_micros
        with self._lock:
            self._challenges[nonce] = expires_at

    def consume_payment(
        self,
        *,
        tx_hash: str,
        nonce: str,
        require_issued_nonce: bool = False,
        now: datetime | None = None,
    ) -> bool:
        now_dt = _utc_now(now)
        with self._lock:
            if tx_hash in self._used_tx_hashes or nonce in self._used_nonces:
                return False
            if require_issued_nonce:
                if nonce not in self._challenges:
                    return False
                exp = self._challenges.pop(nonce)
                if exp is not None and _utc_now(exp) <= now_dt:
                    return False
            self._used_tx_hashes.add(tx_hash)
            self._used_nonces.add(nonce)
            return True

    def close(self) -> None:
        return None


class SQLiteX402ReplayStore:
    """Thread-safe SQLite x402 challenge and payment replay store."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS x402_challenges (
                    nonce TEXT PRIMARY KEY,
                    resource TEXT NOT NULL,
                    amount_micros INTEGER NOT NULL,
                    expires_at_ts REAL,
                    consumed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS x402_used_payments (
                    key_type TEXT NOT NULL,
                    key_value TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (key_type, key_value)
                );
                """
            )

    def issue_challenge(
        self,
        nonce: str,
        *,
        resource: str,
        amount_micros: int,
        expires_at: datetime | None = None,
    ) -> None:
        exp_ts = _utc_now(expires_at).timestamp() if expires_at is not None else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO x402_challenges (
                    nonce, resource, amount_micros, expires_at_ts, consumed
                )
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(nonce) DO NOTHING
                """,
                (nonce, resource, amount_micros, exp_ts),
            )

    def consume_payment(
        self,
        *,
        tx_hash: str,
        nonce: str,
        require_issued_nonce: bool = False,
        now: datetime | None = None,
    ) -> bool:
        now_dt = _utc_now(now)
        now_ts = now_dt.timestamp()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if require_issued_nonce:
                    row = self._conn.execute(
                        "SELECT expires_at_ts, consumed FROM x402_challenges WHERE nonce = ?",
                        (nonce,),
                    ).fetchone()
                    if row is None or int(row["consumed"]) != 0:
                        self._conn.execute("ROLLBACK")
                        return False
                    if row["expires_at_ts"] is not None and float(row["expires_at_ts"]) <= now_ts:
                        self._conn.execute("ROLLBACK")
                        return False
                    self._conn.execute(
                        "UPDATE x402_challenges SET consumed = 1 WHERE nonce = ?",
                        (nonce,),
                    )

                c1 = self._conn.execute(
                    "INSERT OR IGNORE INTO x402_used_payments (key_type, key_value, created_at) "
                    "VALUES ('tx', ?, ?)",
                    (tx_hash, now_dt.isoformat()),
                )
                c2 = self._conn.execute(
                    "INSERT OR IGNORE INTO x402_used_payments (key_type, key_value, created_at) "
                    "VALUES ('nonce', ?, ?)",
                    (nonce, now_dt.isoformat()),
                )
                if c1.rowcount != 1 or c2.rowcount != 1:
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute("COMMIT")
                return True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_X402_POSTGRES_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_x402_replay_schema",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS x402_challenges (
                nonce TEXT PRIMARY KEY,
                resource TEXT NOT NULL,
                amount_micros BIGINT NOT NULL,
                expires_at_ts DOUBLE PRECISION,
                consumed INTEGER NOT NULL DEFAULT 0
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS x402_used_payments (
                key_type TEXT NOT NULL,
                key_value TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (key_type, key_value)
            )
            """,
        ),
    ),
)


class PostgresX402ReplayStore:
    """Thread-safe PostgreSQL x402 challenge and payment replay store."""

    def __init__(
        self,
        dsn: str = "",
        *,
        conn: Any | None = None,
        pool: PostgresConnectionPool | None = None,
    ) -> None:
        if conn is None and pool is None and not dsn:
            raise ValueError("Provide a PostgreSQL DSN, pool, or explicit DB-API connection")
        self._direct_lock = threading.RLock()
        self._direct_conn = conn
        self._pool = (
            pool if pool is not None else (create_postgres_pool(dsn) if conn is None else None)
        )
        self._owns_pool = conn is None and pool is None
        with self._borrow_conn() as active:
            apply_postgres_migrations(active, _X402_POSTGRES_MIGRATIONS, scope="core_x402")

    @contextmanager
    def _borrow_conn(self) -> Iterator[Any]:
        if self._direct_conn is not None:
            with self._direct_lock:
                yield self._direct_conn
            return
        assert self._pool is not None
        with self._pool.connection() as pooled:
            yield pooled

    def issue_challenge(
        self,
        nonce: str,
        *,
        resource: str,
        amount_micros: int,
        expires_at: datetime | None = None,
    ) -> None:
        exp_ts = _utc_now(expires_at).timestamp() if expires_at is not None else None
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO x402_challenges (
                    nonce, resource, amount_micros, expires_at_ts, consumed
                )
                VALUES (%s, %s, %s, %s, 0)
                ON CONFLICT(nonce) DO NOTHING
                """,
                (nonce, resource, amount_micros, exp_ts),
            )

    def consume_payment(
        self,
        *,
        tx_hash: str,
        nonce: str,
        require_issued_nonce: bool = False,
        now: datetime | None = None,
    ) -> bool:
        now_dt = _utc_now(now)
        now_ts = now_dt.timestamp()
        with self._borrow_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("BEGIN")
            try:
                if require_issued_nonce:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT expires_at_ts, consumed FROM x402_challenges "
                            "WHERE nonce = %s FOR UPDATE",
                            (nonce,),
                        )
                        row = cur.fetchone()
                    if row is None or int(row["consumed"]) != 0:
                        with conn.cursor() as cur:
                            cur.execute("ROLLBACK")
                        return False
                    if row["expires_at_ts"] is not None and float(row["expires_at_ts"]) <= now_ts:
                        with conn.cursor() as cur:
                            cur.execute("ROLLBACK")
                        return False
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE x402_challenges SET consumed = 1 WHERE nonce = %s",
                            (nonce,),
                        )

                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO x402_used_payments (key_type, key_value, created_at) "
                        "VALUES ('tx', %s, %s) ON CONFLICT(key_type, key_value) DO NOTHING",
                        (tx_hash, now_dt.isoformat()),
                    )
                    c1 = int(cur.rowcount or 0)
                    cur.execute(
                        "INSERT INTO x402_used_payments (key_type, key_value, created_at) "
                        "VALUES ('nonce', %s, %s) ON CONFLICT(key_type, key_value) DO NOTHING",
                        (nonce, now_dt.isoformat()),
                    )
                    c2 = int(cur.rowcount or 0)
                if c1 != 1 or c2 != 1:
                    with conn.cursor() as cur:
                        cur.execute("ROLLBACK")
                    return False
                with conn.cursor() as cur:
                    cur.execute("COMMIT")
                return True
            except Exception:
                with conn.cursor() as cur:
                    cur.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._direct_lock:
            if self._direct_conn is not None:
                self._direct_conn.close()
            elif self._owns_pool and self._pool is not None:
                self._pool.close()


def create_x402_replay_store(dsn: str | Path | None = None) -> X402ReplayStore:
    """Create InMemoryX402ReplayStore, PostgresX402ReplayStore, or SQLiteX402ReplayStore."""
    if dsn is None:
        return InMemoryX402ReplayStore()
    if is_postgres_dsn(dsn):
        return PostgresX402ReplayStore(str(dsn))
    return SQLiteX402ReplayStore(normalize_sqlite_path(dsn))
