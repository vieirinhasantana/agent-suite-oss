"""In-memory, SQLite, and PostgreSQL revocation and JWT replay (jti) stores."""

from __future__ import annotations

import contextlib
import importlib
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core_auth.domain.ports import RevocationStore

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
            "PostgreSQL backend requested, but neither 'psycopg' nor 'psycopg2' is installed."
        ) from exc


class InMemoryRevocationStore:
    """Thread-safe in-memory store for revoked attestation or mandate identifiers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._revoked: dict[str, tuple[str | None, datetime | None]] = {}

    def revoke(
        self,
        item_id: str,
        *,
        reason: str | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        with self._lock:
            self._revoked[item_id] = (reason, expires_at)

    def is_revoked(self, item_id: str) -> bool:
        with self._lock:
            return item_id in self._revoked

    def list_revoked(self) -> list[str]:
        with self._lock:
            return sorted(self._revoked)

    def close(self) -> None:
        return None


class SQLiteRevocationStore:
    """Thread-safe SQLite store for revoked attestation or mandate identifiers."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_revocations (
                    item_id TEXT PRIMARY KEY,
                    reason TEXT,
                    revoked_at TEXT NOT NULL,
                    expires_at TEXT
                )
                """
            )

    def revoke(
        self,
        item_id: str,
        *,
        reason: str | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_revocations (item_id, reason, revoked_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                    reason = excluded.reason,
                    revoked_at = excluded.revoked_at,
                    expires_at = excluded.expires_at
                """,
                (
                    item_id,
                    reason,
                    datetime.now(UTC).isoformat(),
                    expires_at.isoformat() if expires_at else None,
                ),
            )

    def is_revoked(self, item_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM auth_revocations WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            return row is not None

    def list_revoked(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT item_id FROM auth_revocations ORDER BY item_id"
            ).fetchall()
            return [str(r["item_id"]) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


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


class PostgresRevocationStore:
    """Thread-safe PostgreSQL store for revoked attestation or mandate identifiers."""

    def __init__(
        self,
        dsn: str = "",
        *,
        conn: Any | None = None,
        pool: Any | None = None,
    ) -> None:
        if conn is None and pool is None and not dsn:
            raise ValueError("Provide a PostgreSQL DSN, pool, or explicit DB-API connection")
        self._direct_lock = threading.RLock()
        self._direct_conn = conn
        self._pool = pool
        self._owns_pool = False
        if self._direct_conn is None and self._pool is None:
            self._direct_conn = _connect_postgres(dsn)
        with (
            self._borrow_conn() as active,
            _pg_ddl_lock(active, "agent_suite:ddl:auth_revocations"),
            active.cursor() as cur,
        ):
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_revocations (
                    item_id TEXT PRIMARY KEY,
                    reason TEXT,
                    revoked_at TEXT NOT NULL,
                    expires_at TEXT
                )
                """
            )

    @contextmanager
    def _borrow_conn(self) -> Iterator[Any]:
        if self._direct_conn is not None:
            with self._direct_lock:
                yield self._direct_conn
            return
        assert self._pool is not None
        with self._pool.connection() as pooled:
            yield pooled

    def revoke(
        self,
        item_id: str,
        *,
        reason: str | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO auth_revocations (item_id, reason, revoked_at, expires_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT(item_id) DO UPDATE SET
                    reason = EXCLUDED.reason,
                    revoked_at = EXCLUDED.revoked_at,
                    expires_at = EXCLUDED.expires_at
                """,
                (
                    item_id,
                    reason,
                    datetime.now(UTC).isoformat(),
                    expires_at.isoformat() if expires_at else None,
                ),
            )

    def is_revoked(self, item_id: str) -> bool:
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT item_id FROM auth_revocations WHERE item_id = %s",
                (item_id,),
            )
            return cur.fetchone() is not None

    def list_revoked(self) -> list[str]:
        with self._borrow_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT item_id FROM auth_revocations ORDER BY item_id")
            return [str(r["item_id"]) for r in cur.fetchall()]

    def close(self) -> None:
        with self._direct_lock:
            if self._direct_conn is not None:
                self._direct_conn.close()
            elif self._owns_pool and self._pool is not None:
                self._pool.close()


def create_revocation_store(dsn: str | Path | None = None) -> RevocationStore:
    """Create InMemoryRevocationStore (None), PostgresRevocationStore, or SQLiteRevocationStore."""
    if dsn is None:
        return InMemoryRevocationStore()
    if _is_postgres_dsn(dsn):
        return PostgresRevocationStore(str(dsn))
    return SQLiteRevocationStore(_normalize_sqlite_path(dsn))


class InMemoryJtiStore:
    """Thread-safe in-memory single-use JWT ID (jti) replay guard."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._seen: dict[str, datetime | None] = {}

    def consume_jti(self, jti: str, *, expires_at: datetime | None = None) -> bool:
        now = datetime.now(UTC)
        with self._lock:
            expired = [k for k, exp in self._seen.items() if exp is not None and exp <= now]
            for k in expired:
                del self._seen[k]
            if jti in self._seen:
                return False
            self._seen[jti] = expires_at
            return True

    def close(self) -> None:
        return None


class SQLiteJtiStore:
    """Thread-safe SQLite single-use JWT ID (jti) replay guard."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_used_jti (
                    jti TEXT PRIMARY KEY,
                    expires_at_ts REAL
                )
                """
            )

    def consume_jti(self, jti: str, *, expires_at: datetime | None = None) -> bool:
        now_ts = datetime.now(UTC).timestamp()
        exp_ts = expires_at.timestamp() if expires_at is not None else None
        with self._lock:
            self._conn.execute(
                "DELETE FROM auth_used_jti WHERE expires_at_ts IS NOT NULL AND expires_at_ts <= ?",
                (now_ts,),
            )
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO auth_used_jti (jti, expires_at_ts) VALUES (?, ?)",
                (jti, exp_ts),
            )
            return cur.rowcount == 1

    def close(self) -> None:
        with self._lock:
            self._conn.close()
