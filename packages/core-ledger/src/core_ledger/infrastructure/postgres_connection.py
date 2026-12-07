"""Database DSN detection and plug-and-play PostgreSQL DB-API connector."""

from __future__ import annotations

import importlib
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
