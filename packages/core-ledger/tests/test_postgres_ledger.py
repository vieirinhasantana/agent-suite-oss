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



def test_postgres_pool_reconnect_migrations_and_expire_reservations() -> None:
    from core_ledger import PostgresConnectionPool

    created_conns: list[_FakePgConnection] = []

    def make_conn(_dsn: str) -> _FakePgConnection:
        c = _FakePgConnection()
        created_conns.append(c)
        return c

    pool = PostgresConnectionPool("postgresql://user:pass@localhost/db", connector=make_conn)
    ledger = PostgresLedger(pool=pool)

    # First connection was created and schema migration v1 applied
    assert len(created_conns) == 1
    assert any("schema_migrations" in s for s in created_conns[0].executed_sql)

    # Reserve with short TTL, simulate dropped connection, ensure pool auto-reconnects
    now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    ledger.reserve(
        agent_id="pool-agent",
        amount_micros=to_micros("3.00"),
        currency="USD",
        idempotency_key="exp-1",
        daily_hard_cap_micros=to_micros("10.00"),
        expires_at=now + timedelta(seconds=30),
        now=now,
    )
    expired_count = ledger.expire_stale_reservations(now=now + timedelta(minutes=1))
    assert expired_count == 1
    spend_after = ledger.get_daily_spend("pool-agent", "USD", now=now + timedelta(minutes=1))
    assert spend_after.pending_micros == 0

    # Mark closed on fallback connection to trigger automatic reconnect
    shared_sqlite = created_conns[0]._sqlite
    pool._fallback_conn.close()
    assert len(created_conns) == 1
    with pool.connection() as conn2:
        assert conn2 is created_conns[1]
        assert len(created_conns) == 2
    _ = shared_sqlite
    pool.close()

    # Also verify SQLite expire_stale_reservations
    sq = SQLiteLedger(":memory:")
    sq.reserve(
        agent_id="sq-agent",
        amount_micros=to_micros("2.00"),
        currency="USD",
        idempotency_key="sq-exp-1",
        expires_at=now + timedelta(seconds=10),
        now=now,
    )
    assert sq.expire_stale_reservations(now=now + timedelta(seconds=20)) == 1
    assert sq.expire_stale_reservations(now=now + timedelta(seconds=30)) == 0
    sq.close()



class _FakeAsyncLedgerCursor:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cur: sqlite3.Cursor | None = None
        self.rowcount = 0

    async def __aenter__(self) -> _FakeAsyncLedgerCursor:
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._cur is not None:
            self._cur.close()

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        norm = " ".join(sql.split())
        if norm.startswith("SELECT pg_advisory_xact_lock"):
            return
        translated = re.sub(r"\s+FOR UPDATE\b", "", sql).replace("%s", "?")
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


class _FakeAsyncLedgerConn:
    def __init__(self) -> None:
        self.closed = False
        self._sqlite = sqlite3.connect(
            ":memory:", isolation_level=None, check_same_thread=False
        )
        self._sqlite.row_factory = sqlite3.Row

    def cursor(self) -> _FakeAsyncLedgerCursor:
        return _FakeAsyncLedgerCursor(self._sqlite)

    async def close(self) -> None:
        self.closed = True
        self._sqlite.close()


def test_lock_free_pool_concurrency() -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager

    from core_ledger import PostgresConnectionPool

    class _ConcurrentPool(PostgresConnectionPool):
        def __init__(self) -> None:
            self._shared_conns = [_FakePgConnection(), _FakePgConnection(), _FakePgConnection()]
            for c in self._shared_conns:
                PostgresLedger(conn=c)
            self._idx = 0
            self._mode = "concurrent_test"
            self._backend_pool = None
            self._fallback_conn = None
            self._pick_lock = threading.Lock()

        @contextmanager  # type: ignore[override]
        def connection(self):  # type: ignore[no-untyped-def]
            with self._pick_lock:
                c = self._shared_conns[self._idx % len(self._shared_conns)]
                self._idx += 1
            yield c

    c_pool = _ConcurrentPool()
    pg_ledger = PostgresLedger(pool=c_pool)
    orig_advisory = pg_ledger._advisory_lock

    def slow_advisory(agent_id: str, currency: str, day_utc: str) -> None:
        time.sleep(0.06)
        orig_advisory(agent_id, currency, day_utc)

    pg_ledger._advisory_lock = slow_advisory  # type: ignore[method-assign]
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as ex:
        list(
            ex.map(
                lambda i: pg_ledger.reserve(
                    agent_id=f"ag-{i}",
                    amount_micros=to_micros("1.00"),
                    currency="USD",
                    idempotency_key=f"conc-{i}",
                    now=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
                ),
                range(3),
            )
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.15
    pg_ledger.close()


async def test_native_async_postgres_ledger() -> None:
    from core_ledger import (
        AsyncLedgerRepository,
        AsyncPostgresConnectionPool,
        AsyncPostgresLedger,
    )

    async def _connect_async(_dsn: str) -> _FakeAsyncLedgerConn:
        return _FakeAsyncLedgerConn()

    async_pool = AsyncPostgresConnectionPool(
        "postgresql://user:pass@localhost/db", connector=_connect_async
    )
    async with AsyncPostgresLedger(pool=async_pool) as async_ledger:
        assert isinstance(async_ledger, AsyncLedgerRepository)
        now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
        res = await async_ledger.reserve(
            agent_id="async-agent",
            amount_micros=to_micros("5.00"),
            currency="USD",
            idempotency_key="ares-1",
            daily_hard_cap_micros=to_micros("10.00"),
            expires_at=now + timedelta(minutes=5),
            now=now,
        )
        assert res.status == ReservationStatus.PENDING
        settled_r, tx, receipt = await async_ledger.settle(
            res.id, protocol="x402", actual_amount_micros=to_micros("4.00"), now=now
        )
        assert settled_r.status == ReservationStatus.SETTLED
        assert tx.amount_micros == to_micros("4.00")
        assert receipt.receipt_hash

        spend = await async_ledger.get_daily_spend("async-agent", "USD", now=now)
        assert spend.settled_micros == to_micros("4.00")
        assert "x402" in await async_ledger.export_transactions_csv("async-agent")
    await async_pool.aclose()
