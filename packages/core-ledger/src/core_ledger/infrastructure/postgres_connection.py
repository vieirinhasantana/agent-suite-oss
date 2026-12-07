"""Database DSN detection, plug-and-play PostgreSQL connector, and connection pool."""

from __future__ import annotations

import contextlib
import importlib
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_POSTGRES_PREFIXES = ("postgresql://", "postgres://", "postgresql+psycopg://")


def is_postgres_dsn(dsn: str | Path) -> bool:
    """Return True when dsn targets PostgreSQL rather than a SQLite path."""
    text = str(dsn).strip().lower()
    return text.startswith(_POSTGRES_PREFIXES)


def normalize_sqlite_path(dsn: str | Path) -> str:
    """Normalize an optional sqlite:/// URI into a SQLite file path or :memory:."""
    text = str(dsn).strip()
    lower = text.lower()
    if lower == "sqlite:///:memory:":
        return ":memory:"
    if lower.startswith("sqlite:///"):
        return text[len("sqlite:///") :]
    return text


def normalize_postgres_dsn(dsn: str) -> str:
    """Normalize postgres:// or postgresql+psycopg:// URLs into standard postgresql://."""
    stripped = dsn.strip()
    lower = stripped.lower()
    if lower.startswith("postgresql+psycopg://"):
        return f"postgresql://{stripped[len('postgresql+psycopg://') :]}"
    if lower.startswith("postgres://"):
        return f"postgresql://{stripped[len('postgres://') :]}"
    return stripped


def connect_postgres(dsn: str) -> Any:
    """Open a dict-row autocommit PostgreSQL connection using psycopg (v3) or psycopg2."""
    pg_dsn = normalize_postgres_dsn(dsn)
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
            "Install PostgreSQL support via `pip install 'agent-suite-oss[postgres]'` "
            "or `uv sync --extra postgres`."
        ) from exc


def _is_connection_healthy(conn: Any) -> bool:
    if getattr(conn, "closed", False):
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return True
    except Exception:
        return False


class PostgresConnectionPool:
    """Pooled PostgreSQL connector with health checks and automatic reconnect."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        max_retries: int = 1,
        connector: Callable[[str], Any] | None = None,
    ) -> None:
        self._dsn = normalize_postgres_dsn(dsn)
        self._min_size = max(1, min_size)
        self._max_size = max(self._min_size, max_size)
        self._max_retries = max(0, max_retries)
        self._connector = connector or connect_postgres
        self._lock = threading.RLock()
        self._mode = "fallback"
        self._backend_pool: Any | None = None
        self._fallback_conn: Any | None = None
        self._init_backend()

    def _init_backend(self) -> None:
        if self._connector is not connect_postgres:
            return
        try:
            psycopg = importlib.import_module("psycopg")
            rows = importlib.import_module("psycopg.rows")
            psycopg_pool = importlib.import_module("psycopg_pool")
            self._backend_pool = psycopg_pool.ConnectionPool(
                self._dsn,
                min_size=self._min_size,
                max_size=self._max_size,
                kwargs={"row_factory": rows.dict_row, "autocommit": True},
                open=True,
            )
            _ = psycopg
            self._mode = "psycopg_pool"
            return
        except ImportError:
            pass

        try:
            psycopg2_pool = importlib.import_module("psycopg2.pool")
            extras = importlib.import_module("psycopg2.extras")
            self._backend_pool = psycopg2_pool.ThreadedConnectionPool(
                self._min_size,
                self._max_size,
                self._dsn,
                cursor_factory=extras.RealDictCursor,
            )
            self._mode = "psycopg2_pool"
        except ImportError:
            self._mode = "fallback"

    def _acquire_fallback(self) -> Any:
        if self._fallback_conn is None or not _is_connection_healthy(self._fallback_conn):
            if self._fallback_conn is not None:
                with contextlib.suppress(Exception):
                    self._fallback_conn.close()
            self._fallback_conn = self._connector(self._dsn)
        return self._fallback_conn

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """Borrow a healthy DB-API connection, reconnecting automatically if closed."""
        if self._mode == "psycopg_pool" and self._backend_pool is not None:
            with self._backend_pool.connection() as conn:
                if not _is_connection_healthy(conn):
                    fresh = self._connector(self._dsn)
                    try:
                        yield fresh
                    finally:
                        with contextlib.suppress(Exception):
                            fresh.close()
                    return
                yield conn
            return

        if self._mode == "psycopg2_pool" and self._backend_pool is not None:
            conn = self._backend_pool.getconn()
            put_close = False
            try:
                conn.autocommit = True
                if not _is_connection_healthy(conn):
                    put_close = True
                    self._backend_pool.putconn(conn, close=True)
                    conn = self._backend_pool.getconn()
                    conn.autocommit = True
                    put_close = False
                yield conn
            finally:
                with contextlib.suppress(Exception):
                    self._backend_pool.putconn(conn, close=put_close)
            return

        with self._lock:
            conn = self._acquire_fallback()
            try:
                yield conn
            except Exception:
                if not _is_connection_healthy(conn):
                    with contextlib.suppress(Exception):
                        conn.close()
                    self._fallback_conn = None
                raise

    def close(self) -> None:
        """Close the underlying pool or fallback connection."""
        with self._lock:
            if self._backend_pool is not None:
                if self._mode == "psycopg_pool":
                    self._backend_pool.close()
                elif self._mode == "psycopg2_pool":
                    self._backend_pool.closeall()
                self._backend_pool = None
            if self._fallback_conn is not None:
                with contextlib.suppress(Exception):
                    self._fallback_conn.close()
                self._fallback_conn = None


def create_postgres_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 10,
    max_retries: int = 1,
) -> PostgresConnectionPool:
    """Create a PostgresConnectionPool for a given PostgreSQL DSN."""
    return PostgresConnectionPool(
        dsn, min_size=min_size, max_size=max_size, max_retries=max_retries
    )
