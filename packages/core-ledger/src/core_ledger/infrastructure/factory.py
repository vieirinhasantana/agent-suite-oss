"""Plug-and-play ledger factory selecting SQLite or PostgreSQL from a DSN."""

from __future__ import annotations

from pathlib import Path

from core_ledger.domain.ports import LedgerRepository
from core_ledger.infrastructure.postgres_connection import is_postgres_dsn, normalize_sqlite_path
from core_ledger.infrastructure.postgres_ledger import PostgresLedger
from core_ledger.infrastructure.sqlite_ledger import SQLiteLedger


def create_ledger(dsn: str | Path = ":memory:") -> LedgerRepository:
    """Create a PostgresLedger for postgresql:// DSNs or SQLiteLedger otherwise."""
    if is_postgres_dsn(dsn):
        return PostgresLedger(str(dsn))
    return SQLiteLedger(normalize_sqlite_path(dsn))
