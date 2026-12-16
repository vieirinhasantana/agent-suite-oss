"""Native async PostgreSQL connection pool and sub-ledger (psycopg v3 async)."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from types import TracebackType
from typing import Any

from core_ledger.domain.exceptions import (
    IdempotencyConflictError,
    InsufficientBudgetError,
    InvalidReservationStateError,
    ReservationNotFoundError,
)
from core_ledger.domain.models import (
    DailySpendSummary,
    Receipt,
    Reservation,
    ReservationStatus,
    Transaction,
    compute_ledger_payload_hash,
)
from core_ledger.infrastructure.csv_exporter import export_transactions_to_csv
from core_ledger.infrastructure.migrations import _supports_pg_advisory_lock
from core_ledger.infrastructure.postgres_connection import normalize_postgres_dsn
from core_ledger.infrastructure.postgres_schema import POSTGRES_LEDGER_MIGRATIONS
from core_ledger.infrastructure.sqlite_schema import (
    canonical_hash,
    receipt_from_tx,
    row_to_reservation,
    row_to_transaction,
    to_epoch_us,
    to_iso,
    utc_now,
)

AsyncConnector = Callable[[str], Awaitable[Any]]


async def connect_async_postgres(dsn: str) -> Any:
    """Open an async dict-row autocommit psycopg (v3) connection."""
    pg_dsn = normalize_postgres_dsn(dsn)
    try:
        psycopg = importlib.import_module("psycopg")
        rows = importlib.import_module("psycopg.rows")
    except ImportError as exc:
        raise ImportError(
            "Async PostgreSQL backend requires 'psycopg>=3.2' (with async support). "
            "Install via `pip install 'agent-suite-oss[async-postgres]'`."
        ) from exc
    return await psycopg.AsyncConnection.connect(
        pg_dsn, row_factory=rows.dict_row, autocommit=True
    )


async def _is_async_conn_healthy(conn: Any) -> bool:
    if getattr(conn, "closed", False):
        return False
    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT 1")
            await cur.fetchone()
        return True
    except Exception:
        return False


class AsyncPostgresConnectionPool:
    """Async PostgreSQL connection pool backed by psycopg_pool.AsyncConnectionPool."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        connector: AsyncConnector | None = None,
    ) -> None:
        self._dsn = normalize_postgres_dsn(dsn)
        self._min_size = max(1, min_size)
        self._max_size = max(self._min_size, max_size)
        self._connector = connector
        self._pool: Any | None = None
        self._fallback_conn: Any | None = None
        self._fallback_lock = asyncio.Lock()
        self._opened = False

    async def open(self) -> None:
        """Initialize the underlying psycopg_pool.AsyncConnectionPool if available."""
        if self._opened:
            return
        if self._connector is None:
            try:
                rows = importlib.import_module("psycopg.rows")
                psycopg_pool = importlib.import_module("psycopg_pool")
                self._pool = psycopg_pool.AsyncConnectionPool(
                    self._dsn,
                    min_size=self._min_size,
                    max_size=self._max_size,
                    kwargs={"row_factory": rows.dict_row, "autocommit": True},
                    open=False,
                )
                await self._pool.open()
            except ImportError:
                self._pool = None
        self._opened = True

    async def __aenter__(self) -> AsyncPostgresConnectionPool:
        await self.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        """Borrow a healthy async PostgreSQL connection from the pool."""
        if not self._opened:
            await self.open()
        if self._pool is not None:
            async with self._pool.connection() as conn:
                yield conn
            return

        async with self._fallback_lock:
            conn_fn = self._connector or connect_async_postgres
            if self._fallback_conn is None or not await _is_async_conn_healthy(
                self._fallback_conn
            ):
                if self._fallback_conn is not None:
                    with contextlib.suppress(Exception):
                        await self._fallback_conn.close()
                self._fallback_conn = await conn_fn(self._dsn)
            yield self._fallback_conn

    async def aclose(self) -> None:
        """Close the async pool or fallback connection."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
        if self._fallback_conn is not None:
            with contextlib.suppress(Exception):
                await self._fallback_conn.close()
            self._fallback_conn = None
        self._opened = False


def create_async_postgres_pool(
    dsn: str, *, min_size: int = 1, max_size: int = 10
) -> AsyncPostgresConnectionPool:
    """Create an AsyncPostgresConnectionPool for a PostgreSQL DSN."""
    return AsyncPostgresConnectionPool(dsn, min_size=min_size, max_size=max_size)


async def _apg_exec(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> int:
    async with conn.cursor() as cur:
        await cur.execute(sql, params)
        return int(cur.rowcount or 0)


async def _apg_one(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
    async with conn.cursor() as cur:
        await cur.execute(sql, params)
        return await cur.fetchone()


async def _apg_all(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    async with conn.cursor() as cur:
        await cur.execute(sql, params)
        return list(await cur.fetchall())


@asynccontextmanager
async def _async_pg_ddl_lock(conn: Any, lock_key: str) -> AsyncIterator[None]:
    if not _supports_pg_advisory_lock(conn):
        yield
        return
    if bool(getattr(conn, "autocommit", True)):
        await _apg_exec(conn, "SELECT pg_advisory_lock(hashtext(%s))", (lock_key,))
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                await _apg_exec(conn, "SELECT pg_advisory_unlock(hashtext(%s))", (lock_key,))
        return
    await _apg_exec(conn, "SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))
    yield


async def apply_async_postgres_migrations(
    conn: Any,
    migrations: Sequence[Any],
    *,
    scope: str = "default",
) -> list[int]:
    """Apply pending SQL migrations idempotently over an async PostgreSQL connection."""
    async with _async_pg_ddl_lock(conn, "agent_suite:ddl:schema_migrations"):
        await _apg_exec(
            conn,
            """
            CREATE TABLE IF NOT EXISTS agent_suite_schema_migrations (
                scope TEXT NOT NULL,
                version INTEGER NOT NULL,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                PRIMARY KEY (scope, version)
            )
            """,
        )
        rows = await _apg_all(
            conn,
            "SELECT version FROM agent_suite_schema_migrations WHERE scope = %s",
            (scope,),
        )
        existing = {int(r["version"] if isinstance(r, dict) else r[0]) for r in rows}
        applied: list[int] = []
        for mig in sorted(migrations, key=lambda m: m.version):
            if mig.version in existing:
                continue
            for stmt in mig.statements:
                await _apg_exec(conn, stmt)
            await _apg_exec(
                conn,
                "INSERT INTO agent_suite_schema_migrations (scope, version, name, applied_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (scope, version) DO NOTHING",
                (scope, mig.version, mig.name, to_iso(utc_now())),
            )
            applied.append(mig.version)
        return applied


class AsyncPostgresLedger:
    """Native non-blocking async PostgreSQL sub-ledger implementing AsyncLedgerRepository."""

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
        """Ensure PostgreSQL pool is open and migrations are applied idempotently."""
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            if self._owns_pool and self._pool is not None:
                await self._pool.open()
            async with self._borrow_conn() as conn:
                await apply_async_postgres_migrations(
                    conn, POSTGRES_LEDGER_MIGRATIONS, scope="core_ledger"
                )
            self._initialized = True

    async def __aenter__(self) -> AsyncPostgresLedger:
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

    @asynccontextmanager
    async def _tx(self) -> AsyncIterator[Any]:
        await self.initialize()
        async with self._borrow_conn() as conn:
            await _apg_exec(conn, "BEGIN")
            try:
                yield conn
            except InvalidReservationStateError:
                await _apg_exec(conn, "COMMIT")
                raise
            except Exception:
                with contextlib.suppress(Exception):
                    await _apg_exec(conn, "ROLLBACK")
                raise
            else:
                await _apg_exec(conn, "COMMIT")

    async def _advisory_lock(
        self, conn: Any, agent_id: str, currency: str, day_utc: str
    ) -> None:
        lock_key = f"ledger:{agent_id}:{currency}:{day_utc}"
        await _apg_exec(conn, "SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))

    async def _expire_stale(self, conn: Any, now_dt: datetime) -> int:
        return await _apg_exec(
            conn,
            """
            UPDATE reservations
            SET status = %s, updated_at = %s
            WHERE status = %s
              AND expires_at_epoch_us IS NOT NULL
              AND expires_at_epoch_us <= %s
            """,
            (
                ReservationStatus.EXPIRED.value,
                to_iso(now_dt),
                ReservationStatus.PENDING.value,
                to_epoch_us(now_dt),
            ),
        )

    async def _committed_micros(
        self, conn: Any, agent_id: str, currency: str, day_utc: str
    ) -> tuple[int, int]:
        settled_row = await _apg_one(
            conn,
            "SELECT COALESCE(SUM(amount_micros), 0) AS total FROM transactions "
            "WHERE agent_id = %s AND currency = %s AND created_day_utc = %s",
            (agent_id, currency, day_utc),
        )
        pending_row = await _apg_one(
            conn,
            "SELECT COALESCE(SUM(amount_micros), 0) AS total FROM reservations "
            "WHERE agent_id = %s AND currency = %s AND created_day_utc = %s "
            "AND status IN (%s, %s)",
            (
                agent_id,
                currency,
                day_utc,
                ReservationStatus.PENDING.value,
                ReservationStatus.APPROVED.value,
            ),
        )
        assert settled_row is not None and pending_row is not None
        return int(settled_row["total"]), int(pending_row["total"])

    async def _assert_daily_cap(
        self,
        conn: Any,
        agent_id: str,
        currency: str,
        day_utc: str,
        amount_micros: int,
        cap_micros: int | None,
    ) -> None:
        if cap_micros is None:
            return
        settled, pending = await self._committed_micros(conn, agent_id, currency, day_utc)
        if settled + pending + amount_micros > cap_micros:
            raise InsufficientBudgetError(
                f"Daily cap exceeded: committed={settled + pending}, "
                f"requested={amount_micros}, cap={cap_micros}"
            )

    async def expire_stale_reservations(self, *, now: datetime | None = None) -> int:
        """Mark expired pending reservations as EXPIRED and return the count updated."""
        now_dt = utc_now(now)
        async with self._tx() as conn:
            return await self._expire_stale(conn, now_dt)

    async def reserve(
        self,
        *,
        agent_id: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        daily_hard_cap_micros: int | None = None,
        task_id: str | None = None,
        merchant: str | None = None,
        mandate_hash: str | None = None,
        expires_at: datetime | None = None,
        now: datetime | None = None,
        protocol: str = "reservation",
        payload_hash: str | None = None,
    ) -> Reservation:
        """Atomically reserve funds against an agent's daily cap using async Postgres."""
        if amount_micros < 0:
            raise ValueError("amount_micros must be non-negative")
        norm_currency = currency.upper()
        norm_protocol = protocol.strip().lower() or "reservation"
        now_dt = utc_now(now)
        day_utc = now_dt.strftime("%Y-%m-%d")
        resolved_hash = payload_hash or compute_ledger_payload_hash(
            agent_id=agent_id,
            amount_micros=amount_micros,
            currency=norm_currency,
            payee=merchant,
            protocol=norm_protocol,
        )
        fp = canonical_hash(
            {
                "agent_id": agent_id,
                "amount_micros": amount_micros,
                "currency": norm_currency,
                "task_id": task_id,
                "merchant": merchant,
                "mandate_hash": mandate_hash,
                "payload_hash": resolved_hash,
            }
        )
        async with self._tx() as conn:
            await self._advisory_lock(conn, agent_id, norm_currency, day_utc)
            existing = await _apg_one(
                conn,
                "SELECT * FROM reservations WHERE agent_id = %s AND idempotency_key = %s",
                (agent_id, idempotency_key),
            )
            if existing is not None:
                stored_hash = existing["payload_hash"]
                if (stored_hash and stored_hash != resolved_hash) or (
                    existing["request_fingerprint"] != fp
                ):
                    raise IdempotencyConflictError(
                        f"Idempotency key {idempotency_key!r} reused with different payload"
                    )
                return row_to_reservation(existing)

            await self._expire_stale(conn, now_dt)
            await self._assert_daily_cap(
                conn, agent_id, norm_currency, day_utc, amount_micros, daily_hard_cap_micros
            )
            res_id = f"res_{uuid.uuid4().hex}"
            now_iso = to_iso(now_dt)
            await _apg_exec(
                conn,
                """
                INSERT INTO reservations (
                    id, agent_id, amount_micros, currency, status, idempotency_key,
                    payload_hash, request_fingerprint, task_id, merchant, mandate_hash,
                    expires_at, expires_at_epoch_us, created_day_utc, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    res_id,
                    agent_id,
                    amount_micros,
                    norm_currency,
                    ReservationStatus.PENDING.value,
                    idempotency_key,
                    resolved_hash,
                    fp,
                    task_id,
                    merchant,
                    mandate_hash,
                    to_iso(expires_at) if expires_at else None,
                    to_epoch_us(expires_at) if expires_at else None,
                    day_utc,
                    now_iso,
                    now_iso,
                ),
            )
            row = await _apg_one(conn, "SELECT * FROM reservations WHERE id = %s", (res_id,))
            assert row is not None
            return row_to_reservation(row)

    async def _find_async_tx(
        self, conn: Any, agent_id: str, idempotency_key: str, fp: str, payload_hash: str
    ) -> tuple[Transaction, Receipt] | None:
        existing = await _apg_one(
            conn,
            "SELECT * FROM transactions WHERE agent_id = %s AND idempotency_key = %s",
            (agent_id, idempotency_key),
        )
        if existing is None:
            return None
        stored_hash = existing["payload_hash"]
        if (stored_hash and stored_hash != payload_hash) or (existing["request_fingerprint"] != fp):
            raise IdempotencyConflictError(
                f"Idempotency key {idempotency_key!r} reused with different payload"
            )
        tx = row_to_transaction(existing)
        return tx, receipt_from_tx(tx)

    async def settle(
        self,
        reservation_id: str,
        *,
        protocol: str,
        merchant: str | None = None,
        mandate_id: str | None = None,
        mandate_hash: str | None = None,
        receipt_url: str | None = None,
        actual_amount_micros: int | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
        idempotency_key: str | None = None,
        payload_hash: str | None = None,
    ) -> tuple[Reservation, Transaction, Receipt]:
        """Settle a pending reservation into an immutable transaction and receipt."""
        now_dt = utc_now(now)
        now_iso = to_iso(now_dt)
        now_us = to_epoch_us(now_dt)

        async with self._tx() as conn:
            row = await _apg_one(
                conn,
                "SELECT * FROM reservations WHERE id = %s FOR UPDATE",
                (reservation_id,),
            )
            if row is None:
                raise ReservationNotFoundError(f"Reservation {reservation_id!r} not found")
            final_merchant = merchant or row["merchant"] or "unknown"
            tx_idem_key = idempotency_key or f"settle:{reservation_id}"
            check_amount = (
                actual_amount_micros
                if actual_amount_micros is not None
                else int(row["amount_micros"])
            )
            resolved_hash = payload_hash or compute_ledger_payload_hash(
                agent_id=row["agent_id"],
                amount_micros=check_amount,
                currency=row["currency"],
                payee=final_merchant,
                protocol=protocol,
            )
            fp = canonical_hash(
                {
                    "reservation_id": reservation_id,
                    "amount_micros": check_amount,
                    "protocol": protocol,
                    "merchant": final_merchant,
                    "payload_hash": resolved_hash,
                }
            )
            existing_tx = (
                await self._find_async_tx(
                    conn, row["agent_id"], tx_idem_key, fp, resolved_hash
                )
                if idempotency_key is not None
                else None
            )
            if existing_tx is not None:
                return row_to_reservation(row), existing_tx[0], existing_tx[1]

            status = ReservationStatus(row["status"])
            if status == ReservationStatus.SETTLED:
                return await self._handle_settled(
                    conn,
                    row,
                    protocol=protocol,
                    merchant=merchant,
                    actual_amount_micros=actual_amount_micros,
                    payload_hash=payload_hash,
                )
            if status in (ReservationStatus.RELEASED, ReservationStatus.EXPIRED):
                raise InvalidReservationStateError(
                    f"Cannot settle reservation in status {status.value!r}"
                )
            if row["expires_at_epoch_us"] is not None and row["expires_at_epoch_us"] <= now_us:
                await _apg_exec(
                    conn,
                    "UPDATE reservations SET status = %s, updated_at = %s WHERE id = %s",
                    (ReservationStatus.EXPIRED.value, now_iso, reservation_id),
                )
                raise InvalidReservationStateError("Reservation has expired")

            settle_amount = (
                actual_amount_micros
                if actual_amount_micros is not None
                else int(row["amount_micros"])
            )
            if settle_amount < 0:
                raise ValueError("actual_amount_micros must be non-negative")
            if settle_amount > int(row["amount_micros"]):
                raise InsufficientBudgetError(
                    f"Settlement amount {settle_amount} exceeds reserved {row['amount_micros']}"
                )

            tx_id = f"tx_{uuid.uuid4().hex}"
            final_mandate_hash = mandate_hash or row["mandate_hash"]
            r_hash = canonical_hash(
                {
                    "transaction_id": tx_id,
                    "agent_id": row["agent_id"],
                    "protocol": protocol,
                    "merchant": final_merchant,
                    "amount_micros": settle_amount,
                    "currency": row["currency"],
                    "mandate_id": mandate_id,
                    "mandate_hash": final_mandate_hash,
                    "issued_at": now_iso,
                }
            )
            await _apg_exec(
                conn,
                "UPDATE reservations SET status = %s, updated_at = %s WHERE id = %s",
                (ReservationStatus.SETTLED.value, now_iso, reservation_id),
            )
            tx_row = await self._insert_tx(
                conn,
                tx_id=tx_id,
                agent_id=row["agent_id"],
                reservation_id=reservation_id,
                mandate_id=mandate_id,
                mandate_hash=final_mandate_hash,
                task_id=row["task_id"],
                protocol=protocol,
                merchant=final_merchant,
                amount_micros=settle_amount,
                currency=row["currency"],
                idempotency_key=tx_idem_key,
                payload_hash=resolved_hash,
                fingerprint=fp,
                receipt_url=receipt_url,
                receipt_hash=r_hash,
                metadata=dict(metadata or {}),
                day_utc=now_dt.strftime("%Y-%m-%d"),
                now_iso=now_iso,
            )
            updated_res = await _apg_one(
                conn, "SELECT * FROM reservations WHERE id = %s", (reservation_id,)
            )
            assert updated_res is not None
            tx = row_to_transaction(tx_row)
            return row_to_reservation(updated_res), tx, receipt_from_tx(tx)

    async def _handle_settled(
        self,
        conn: Any,
        row: Any,
        *,
        protocol: str,
        merchant: str | None,
        actual_amount_micros: int | None,
        payload_hash: str | None,
    ) -> tuple[Reservation, Transaction, Receipt]:
        tx_row = await _apg_one(
            conn, "SELECT * FROM transactions WHERE reservation_id = %s", (row["id"],)
        )
        if tx_row is None:
            raise InvalidReservationStateError("Settled reservation missing transaction")
        expected_amount = (
            actual_amount_micros
            if actual_amount_micros is not None
            else int(tx_row["amount_micros"])
        )
        expected_hash = payload_hash or compute_ledger_payload_hash(
            agent_id=row["agent_id"],
            amount_micros=expected_amount,
            currency=row["currency"],
            payee=merchant or tx_row["merchant"],
            protocol=protocol,
        )
        stored_hash = tx_row["payload_hash"]
        amount_mismatch = (
            actual_amount_micros is not None
            and actual_amount_micros != int(tx_row["amount_micros"])
        )
        if amount_mismatch or (stored_hash and stored_hash != expected_hash):
            raise IdempotencyConflictError("Reservation already settled with a different payload")
        tx = row_to_transaction(tx_row)
        return row_to_reservation(row), tx, receipt_from_tx(tx)

    async def _insert_tx(
        self,
        conn: Any,
        *,
        tx_id: str,
        agent_id: str,
        reservation_id: str | None,
        mandate_id: str | None,
        mandate_hash: str | None,
        task_id: str | None,
        protocol: str,
        merchant: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        payload_hash: str,
        fingerprint: str,
        receipt_url: str | None,
        receipt_hash: str,
        metadata: dict[str, Any],
        day_utc: str,
        now_iso: str,
    ) -> Any:
        await _apg_exec(
            conn,
            """
            INSERT INTO transactions (
                id, agent_id, reservation_id, mandate_id, mandate_hash, task_id,
                protocol, merchant, amount_micros, currency, idempotency_key,
                payload_hash, request_fingerprint, receipt_url, receipt_hash,
                metadata_json, created_day_utc, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                tx_id,
                agent_id,
                reservation_id,
                mandate_id,
                mandate_hash,
                task_id,
                protocol,
                merchant,
                amount_micros,
                currency,
                idempotency_key,
                payload_hash,
                fingerprint,
                receipt_url,
                receipt_hash,
                json.dumps(metadata, sort_keys=True),
                day_utc,
                now_iso,
            ),
        )
        row = await _apg_one(conn, "SELECT * FROM transactions WHERE id = %s", (tx_id,))
        assert row is not None
        return row

    async def release(
        self, reservation_id: str, *, now: datetime | None = None
    ) -> Reservation:
        """Release a pending reservation so its budget becomes available again."""
        now_iso = to_iso(utc_now(now))
        async with self._tx() as conn:
            row = await _apg_one(
                conn, "SELECT * FROM reservations WHERE id = %s FOR UPDATE", (reservation_id,)
            )
            if row is None:
                raise ReservationNotFoundError(f"Reservation {reservation_id!r} not found")
            status = ReservationStatus(row["status"])
            if status == ReservationStatus.RELEASED:
                return row_to_reservation(row)
            if status == ReservationStatus.SETTLED:
                raise InvalidReservationStateError("Cannot release a settled reservation")
            await _apg_exec(
                conn,
                "UPDATE reservations SET status = %s, updated_at = %s WHERE id = %s",
                (ReservationStatus.RELEASED.value, now_iso, reservation_id),
            )
            updated = await _apg_one(
                conn, "SELECT * FROM reservations WHERE id = %s", (reservation_id,)
            )
            assert updated is not None
            return row_to_reservation(updated)

    async def record_transaction(
        self,
        *,
        agent_id: str,
        protocol: str,
        merchant: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        daily_hard_cap_micros: int | None = None,
        mandate_id: str | None = None,
        mandate_hash: str | None = None,
        task_id: str | None = None,
        receipt_url: str | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
        payload_hash: str | None = None,
    ) -> tuple[Transaction, Receipt]:
        """Record an idempotent append-only transaction asynchronously."""
        if amount_micros < 0:
            raise ValueError("amount_micros must be non-negative")
        norm_currency = currency.upper()
        now_dt = utc_now(now)
        now_iso = to_iso(now_dt)
        day_utc = now_dt.strftime("%Y-%m-%d")
        resolved_hash = payload_hash or compute_ledger_payload_hash(
            agent_id=agent_id,
            amount_micros=amount_micros,
            currency=norm_currency,
            payee=merchant,
            protocol=protocol,
        )
        fp = canonical_hash(
            {
                "agent_id": agent_id,
                "protocol": protocol,
                "merchant": merchant,
                "amount_micros": amount_micros,
                "currency": norm_currency,
                "mandate_id": mandate_id,
                "mandate_hash": mandate_hash,
                "task_id": task_id,
                "payload_hash": resolved_hash,
            }
        )
        async with self._tx() as conn:
            await self._advisory_lock(conn, agent_id, norm_currency, day_utc)
            existing = await self._find_async_tx(conn, agent_id, idempotency_key, fp, resolved_hash)
            if existing is not None:
                return existing

            await self._expire_stale(conn, now_dt)
            await self._assert_daily_cap(
                conn, agent_id, norm_currency, day_utc, amount_micros, daily_hard_cap_micros
            )
            tx_id = f"tx_{uuid.uuid4().hex}"
            r_hash = canonical_hash(
                {
                    "transaction_id": tx_id,
                    "agent_id": agent_id,
                    "protocol": protocol,
                    "merchant": merchant,
                    "amount_micros": amount_micros,
                    "currency": norm_currency,
                    "mandate_id": mandate_id,
                    "mandate_hash": mandate_hash,
                    "issued_at": now_iso,
                }
            )
            row = await self._insert_tx(
                conn,
                tx_id=tx_id,
                agent_id=agent_id,
                reservation_id=None,
                mandate_id=mandate_id,
                mandate_hash=mandate_hash,
                task_id=task_id,
                protocol=protocol,
                merchant=merchant,
                amount_micros=amount_micros,
                currency=norm_currency,
                idempotency_key=idempotency_key,
                payload_hash=resolved_hash,
                fingerprint=fp,
                receipt_url=receipt_url,
                receipt_hash=r_hash,
                metadata=dict(metadata or {}),
                day_utc=now_dt.strftime("%Y-%m-%d"),
                now_iso=now_iso,
            )
            tx = row_to_transaction(row)
            return tx, receipt_from_tx(tx)

    async def get_daily_spend(
        self,
        agent_id: str,
        currency: str,
        *,
        day_utc: str | None = None,
        now: datetime | None = None,
    ) -> DailySpendSummary:
        """Return settled and active pending micro-units for an agent on a given UTC day."""
        now_dt = utc_now(now)
        target_day = day_utc or now_dt.strftime("%Y-%m-%d")
        norm_currency = currency.upper()
        async with self._tx() as conn:
            await self._expire_stale(conn, now_dt)
            settled, pending = await self._committed_micros(
                conn, agent_id, norm_currency, target_day
            )
        return DailySpendSummary(
            agent_id=agent_id,
            currency=norm_currency,
            day_utc=target_day,
            settled_micros=settled,
            pending_micros=pending,
            total_committed_micros=settled + pending,
        )

    async def list_transactions(
        self, agent_id: str | None = None, *, limit: int = 100
    ) -> list[Transaction]:
        """List immutable transactions ordered newest-first."""
        await self.initialize()
        async with self._borrow_conn() as conn:
            if agent_id is not None:
                rows = await _apg_all(
                    conn,
                    "SELECT * FROM transactions WHERE agent_id = %s "
                    "ORDER BY created_at DESC LIMIT %s",
                    (agent_id, limit),
                )
            else:
                rows = await _apg_all(
                    conn,
                    "SELECT * FROM transactions ORDER BY created_at DESC LIMIT %s",
                    (limit,),
                )
        return [row_to_transaction(r) for r in rows]

    async def export_transactions_csv(self, agent_id: str | None = None) -> str:
        """Export transactions as RFC 4180 CSV."""
        txs = await self.list_transactions(agent_id=agent_id, limit=100_000)
        return export_transactions_to_csv(txs)

    async def aclose(self) -> None:
        """Close the async connection or pool."""
        if self._direct_conn is not None:
            await self._direct_conn.close()
        elif self._owns_pool and self._pool is not None:
            await self._pool.aclose()
