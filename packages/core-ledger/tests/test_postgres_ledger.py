"""Unit tests for PostgresLedger and create_ledger factory using a DB-API test double."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from core_ledger import (
    IdempotencyConflictError,
    InsufficientBudgetError,
    InvalidReservationStateError,
    PostgresLedger,
    ReservationStatus,
    SQLiteLedger,
    create_ledger,
    is_postgres_dsn,
    normalize_sqlite_path,
    to_micros,
)


class _FakePgCursor:
    def __init__(self, sqlite_conn: sqlite3.Connection, log: list[str]) -> None:
        self._conn = sqlite_conn
        self._log = log
        self._cur: sqlite3.Cursor | None = None
        self.rowcount = 0

    def __enter__(self) -> _FakePgCursor:
        return self

    def __exit__(self, *args: object) -> None:
        if self._cur is not None:
            self._cur.close()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(sql.split())
        self._log.append(normalized)
        if normalized.startswith("SELECT pg_advisory_xact_lock"):
            return
        translated = re.sub(r"\s+FOR UPDATE\b", "", sql)
        translated = translated.replace("%s", "?")
        self._cur = self._conn.execute(translated, params)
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
        self.executed_sql: list[str] = []

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(self._sqlite, self.executed_sql)

    def close(self) -> None:
        self._sqlite.close()


def test_dsn_helpers_and_create_ledger_factory() -> None:
    assert is_postgres_dsn("postgresql://user:pass@localhost:5432/db") is True
    assert is_postgres_dsn("postgres://user:pass@localhost:5432/db") is True
    assert is_postgres_dsn("postgresql+psycopg://localhost/db") is True
    assert is_postgres_dsn("./perkfold.db") is False
    assert is_postgres_dsn("sqlite:///./perkfold.db") is False

    assert normalize_sqlite_path("sqlite:///:memory:") == ":memory:"
    assert normalize_sqlite_path("sqlite:///./data/app.db") == "./data/app.db"
    assert normalize_sqlite_path("./app.db") == "./app.db"

    sqlite_ledger = create_ledger("sqlite:///:memory:")
    assert isinstance(sqlite_ledger, SQLiteLedger)
    sqlite_ledger.close()


def test_postgres_ledger_reserve_settle_release_idempotency_and_csv() -> None:
    fake_conn = _FakePgConnection()
    ledger = PostgresLedger(conn=fake_conn)

    # Verify BIGINT schema and advisory lock usage
    assert any("amount_micros BIGINT NOT NULL" in s for s in fake_conn.executed_sql)

    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    cap = to_micros("10.00")

    res1 = ledger.reserve(
        agent_id="pg-agent",
        amount_micros=to_micros("4.00"),
        currency="USD",
        idempotency_key="pg-idem-1",
        daily_hard_cap_micros=cap,
        merchant="merchant-a",
        now=now,
    )
    assert any("pg_advisory_xact_lock" in s for s in fake_conn.executed_sql)
    assert res1.status == ReservationStatus.PENDING

    # Same idempotency_key returns existing reservation; mismatched payload raises conflict
    replay = ledger.reserve(
        agent_id="pg-agent",
        amount_micros=to_micros("4.00"),
        currency="USD",
        idempotency_key="pg-idem-1",
        daily_hard_cap_micros=cap,
        merchant="merchant-a",
        now=now,
    )
    assert replay.id == res1.id

    with pytest.raises(IdempotencyConflictError):
        ledger.reserve(
            agent_id="pg-agent",
            amount_micros=to_micros("5.00"),
            currency="USD",
            idempotency_key="pg-idem-1",
            daily_hard_cap_micros=cap,
            merchant="merchant-a",
            now=now,
        )

    with pytest.raises(InsufficientBudgetError):
        ledger.reserve(
            agent_id="pg-agent",
            amount_micros=to_micros("7.00"),
            currency="USD",
            idempotency_key="pg-idem-over",
            daily_hard_cap_micros=cap,
            now=now,
        )

    settled_res, tx, receipt = ledger.settle(
        res1.id,
        protocol="x402",
        actual_amount_micros=to_micros("3.50"),
        now=now + timedelta(seconds=5),
    )
    assert settled_res.status == ReservationStatus.SETTLED
    assert tx.amount_micros == to_micros("3.50")
    assert receipt.receipt_hash == tx.receipt_hash
    assert any("FOR UPDATE" in s for s in fake_conn.executed_sql)

    with pytest.raises(InvalidReservationStateError):
        ledger.release(res1.id)

    res2 = ledger.reserve(
        agent_id="pg-agent",
        amount_micros=to_micros("2.00"),
        currency="USD",
        idempotency_key="pg-idem-2",
        daily_hard_cap_micros=cap,
        now=now,
    )
    released = ledger.release(res2.id, now=now + timedelta(seconds=10))
    assert released.status == ReservationStatus.RELEASED

    direct_tx, _ = ledger.record_transaction(
        agent_id="pg-agent",
        protocol="mpp",
        merchant="stream-api",
        amount_micros=to_micros("1.50"),
        currency="USD",
        idempotency_key="pg-direct-1",
        daily_hard_cap_micros=cap,
        now=now + timedelta(seconds=15),
    )
    assert direct_tx.amount_micros == to_micros("1.50")

    spend = ledger.get_daily_spend("pg-agent", "USD", now=now + timedelta(seconds=20))
    assert spend.settled_micros == to_micros("5.00")
    assert spend.pending_micros == 0

    csv_text = ledger.export_transactions_csv("pg-agent")
    assert "x402" in csv_text
    assert "mpp" in csv_text
    ledger.close()
