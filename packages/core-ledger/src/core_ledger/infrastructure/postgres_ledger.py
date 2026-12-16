"""Thread-safe PostgreSQL sub-ledger with advisory-locked atomic transactions."""

from __future__ import annotations

import contextlib
import json
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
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
from core_ledger.infrastructure.postgres_connection import (
    PostgresConnectionPool,
    create_postgres_pool,
)
from core_ledger.infrastructure.postgres_schema import (
    init_postgres_schema,
    pg_execute,
    pg_execute_rowcount,
    pg_fetchall,
    pg_fetchone,
)
from core_ledger.infrastructure.sqlite_schema import (
    canonical_hash,
    receipt_from_tx,
    row_to_reservation,
    row_to_transaction,
    to_epoch_us,
    to_iso,
    utc_now,
)


class PostgresLedger:
    """Atomic PostgreSQL sub-ledger implementing LedgerRepository."""

    def __init__(
        self,
        dsn: str = "",
        *,
        conn: Any | None = None,
        pool: PostgresConnectionPool | None = None,
    ) -> None:
        if conn is None and pool is None and not dsn:
            raise ValueError("Provide a PostgreSQL DSN, pool, or an explicit DB-API connection")
        self._dsn = dsn
        self._direct_lock = threading.RLock()
        self._local = threading.local()
        self._direct_conn = conn
        self._pool: PostgresConnectionPool | None = None
        self._owns_pool = False
        if conn is None:
            self._pool = pool if pool is not None else create_postgres_pool(dsn)
            self._owns_pool = pool is None
        with self._borrow_conn() as active_conn:
            init_postgres_schema(active_conn)

    @property
    def _conn(self) -> Any:
        return getattr(self._local, "conn", self._direct_conn)

    @contextmanager
    def _borrow_conn(self) -> Iterator[Any]:
        if self._direct_conn is not None:
            with self._direct_lock:
                self._local.conn = self._direct_conn
                yield self._direct_conn
            return
        assert self._pool is not None
        with self._pool.connection() as pooled:
            prev = getattr(self._local, "conn", None)
            self._local.conn = pooled
            try:
                yield pooled
            finally:
                self._local.conn = prev

    def _begin(self) -> None:
        pg_execute(self._conn, "BEGIN")

    def _commit(self) -> None:
        pg_execute(self._conn, "COMMIT")

    def _rollback(self) -> None:
        with contextlib.suppress(Exception):
            pg_execute(self._conn, "ROLLBACK")

    def _advisory_lock(self, agent_id: str, currency: str, day_utc: str) -> None:
        lock_key = f"ledger:{agent_id}:{currency}:{day_utc}"
        pg_execute(self._conn, "SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))

    def _expire_stale_reservations(self, now_dt: datetime) -> int:
        return pg_execute_rowcount(
            self._conn,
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

    def expire_stale_reservations(self, *, now: datetime | None = None) -> int:
        """Mark expired pending reservations as EXPIRED and return the count updated."""
        now_dt = utc_now(now)
        with self._borrow_conn():
            self._begin()
            try:
                count = self._expire_stale_reservations(now_dt)
                self._commit()
                return count
            except Exception:
                self._rollback()
                raise

    def _committed_micros_for_day(
        self, agent_id: str, currency: str, day_utc: str
    ) -> tuple[int, int]:
        settled_row = pg_fetchone(
            self._conn,
            """
            SELECT COALESCE(SUM(amount_micros), 0) AS total
            FROM transactions
            WHERE agent_id = %s AND currency = %s AND created_day_utc = %s
            """,
            (agent_id, currency, day_utc),
        )
        pending_row = pg_fetchone(
            self._conn,
            """
            SELECT COALESCE(SUM(amount_micros), 0) AS total
            FROM reservations
            WHERE agent_id = %s AND currency = %s AND created_day_utc = %s
              AND status IN (%s, %s)
            """,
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

    def _assert_daily_cap(
        self,
        agent_id: str,
        currency: str,
        day_utc: str,
        amount_micros: int,
        daily_hard_cap_micros: int | None,
    ) -> None:
        if daily_hard_cap_micros is None:
            return
        settled_micros, pending_micros = self._committed_micros_for_day(
            agent_id, currency, day_utc
        )
        if settled_micros + pending_micros + amount_micros > daily_hard_cap_micros:
            raise InsufficientBudgetError(
                f"Daily cap exceeded: committed={settled_micros + pending_micros}, "
                f"requested={amount_micros}, cap={daily_hard_cap_micros}"
            )

    def _find_idempotent_reservation(
        self, agent_id: str, idempotency_key: str, fingerprint: str, payload_hash: str
    ) -> Reservation | None:
        existing = pg_fetchone(
            self._conn,
            "SELECT * FROM reservations WHERE agent_id = %s AND idempotency_key = %s",
            (agent_id, idempotency_key),
        )
        if existing is None:
            return None
        stored_hash = existing["payload_hash"]
        if (stored_hash and stored_hash != payload_hash) or (
            existing["request_fingerprint"] != fingerprint
        ):
            raise IdempotencyConflictError(
                f"Idempotency key {idempotency_key!r} reused with different payload"
            )
        return row_to_reservation(existing)

    def _insert_reservation(
        self,
        *,
        agent_id: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        payload_hash: str,
        fingerprint: str,
        task_id: str | None,
        merchant: str | None,
        mandate_hash: str | None,
        expires_at: datetime | None,
        now_dt: datetime,
        day_utc: str,
    ) -> Any:
        res_id = f"res_{uuid.uuid4().hex}"
        now_iso = to_iso(now_dt)
        exp_iso = to_iso(expires_at) if expires_at is not None else None
        exp_us = to_epoch_us(expires_at) if expires_at is not None else None
        pg_execute(
            self._conn,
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
                currency,
                ReservationStatus.PENDING.value,
                idempotency_key,
                payload_hash,
                fingerprint,
                task_id,
                merchant,
                mandate_hash,
                exp_iso,
                exp_us,
                day_utc,
                now_iso,
                now_iso,
            ),
        )
        return pg_fetchone(self._conn, "SELECT * FROM reservations WHERE id = %s", (res_id,))

    def reserve(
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
        """Atomically reserve funds against an agent's daily cap."""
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
        fingerprint = canonical_hash(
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

        with self._borrow_conn():
            self._begin()
            try:
                self._advisory_lock(agent_id, norm_currency, day_utc)
                existing = self._find_idempotent_reservation(
                    agent_id, idempotency_key, fingerprint, resolved_hash
                )
                if existing is not None:
                    self._commit()
                    return existing

                self._expire_stale_reservations(now_dt)
                self._assert_daily_cap(
                    agent_id, norm_currency, day_utc, amount_micros, daily_hard_cap_micros
                )
                row = self._insert_reservation(
                    agent_id=agent_id,
                    amount_micros=amount_micros,
                    currency=norm_currency,
                    idempotency_key=idempotency_key,
                    payload_hash=resolved_hash,
                    fingerprint=fingerprint,
                    task_id=task_id,
                    merchant=merchant,
                    mandate_hash=mandate_hash,
                    expires_at=expires_at,
                    now_dt=now_dt,
                    day_utc=day_utc,
                )
                self._commit()
                return row_to_reservation(row)
            except Exception:
                self._rollback()
                raise

    def _handle_settled_reservation(
        self,
        row: Any,
        *,
        protocol: str,
        merchant: str | None,
        actual_amount_micros: int | None,
        payload_hash: str | None,
    ) -> tuple[Reservation, Transaction, Receipt]:
        tx_row = pg_fetchone(
            self._conn,
            "SELECT * FROM transactions WHERE reservation_id = %s",
            (row["id"],),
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
            raise IdempotencyConflictError(
                "Reservation already settled with a different payload"
            )
        self._commit()
        tx = row_to_transaction(tx_row)
        return row_to_reservation(row), tx, receipt_from_tx(tx)

    def _validate_settle_amount(self, row: Any, actual_amount_micros: int | None) -> int:
        settle_amount = (
            actual_amount_micros if actual_amount_micros is not None else int(row["amount_micros"])
        )
        if settle_amount < 0:
            raise ValueError("actual_amount_micros must be non-negative")
        if settle_amount > int(row["amount_micros"]):
            raise InsufficientBudgetError(
                f"Settlement amount {settle_amount} exceeds reserved {row['amount_micros']}"
            )
        return settle_amount

    def _insert_transaction(
        self,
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
        pg_execute(
            self._conn,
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
        return pg_fetchone(self._conn, "SELECT * FROM transactions WHERE id = %s", (tx_id,))

    def settle(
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
        committed = False

        with self._borrow_conn():
            self._begin()
            try:
                row = pg_fetchone(
                    self._conn,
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
                fingerprint = canonical_hash(
                    {
                        "reservation_id": reservation_id,
                        "amount_micros": check_amount,
                        "protocol": protocol,
                        "merchant": final_merchant,
                        "payload_hash": resolved_hash,
                    }
                )
                existing_tx = (
                    self._find_idempotent_transaction(
                        row["agent_id"], tx_idem_key, fingerprint, resolved_hash
                    )
                    if idempotency_key is not None
                    else None
                )
                if existing_tx is not None:
                    self._commit()
                    committed = True
                    return row_to_reservation(row), existing_tx[0], existing_tx[1]

                status = ReservationStatus(row["status"])
                if status == ReservationStatus.SETTLED:
                    res = self._handle_settled_reservation(
                        row,
                        protocol=protocol,
                        merchant=merchant,
                        actual_amount_micros=actual_amount_micros,
                        payload_hash=payload_hash,
                    )
                    committed = True
                    return res
                if status in (ReservationStatus.RELEASED, ReservationStatus.EXPIRED):
                    raise InvalidReservationStateError(
                        f"Cannot settle reservation in status {status.value!r}"
                    )
                if row["expires_at_epoch_us"] is not None and row["expires_at_epoch_us"] <= now_us:
                    pg_execute(
                        self._conn,
                        "UPDATE reservations SET status = %s, updated_at = %s WHERE id = %s",
                        (ReservationStatus.EXPIRED.value, now_iso, reservation_id),
                    )
                    self._commit()
                    committed = True
                    raise InvalidReservationStateError("Reservation has expired")

                settle_amount = self._validate_settle_amount(row, actual_amount_micros)
                tx_id = f"tx_{uuid.uuid4().hex}"
                final_mandate_hash = mandate_hash or row["mandate_hash"]
                receipt_hash = canonical_hash(
                    {
                        "transaction_id": tx_id,
                        "reservation_id": reservation_id,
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

                pg_execute(
                    self._conn,
                    "UPDATE reservations SET status = %s, updated_at = %s WHERE id = %s",
                    (ReservationStatus.SETTLED.value, now_iso, reservation_id),
                )
                tx_row = self._insert_transaction(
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
                    fingerprint=fingerprint,
                    receipt_url=receipt_url,
                    receipt_hash=receipt_hash,
                    metadata=dict(metadata or {}),
                    day_utc=now_dt.strftime("%Y-%m-%d"),
                    now_iso=now_iso,
                )
                updated_res = pg_fetchone(
                    self._conn,
                    "SELECT * FROM reservations WHERE id = %s",
                    (reservation_id,),
                )
                assert updated_res is not None
                self._commit()
                committed = True
                tx = row_to_transaction(tx_row)
                return row_to_reservation(updated_res), tx, receipt_from_tx(tx)
            except Exception:
                if not committed:
                    self._rollback()
                raise

    def release(self, reservation_id: str, *, now: datetime | None = None) -> Reservation:
        """Release a pending reservation so its budget becomes available again."""
        now_iso = to_iso(utc_now(now))
        with self._borrow_conn():
            self._begin()
            try:
                row = pg_fetchone(
                    self._conn,
                    "SELECT * FROM reservations WHERE id = %s FOR UPDATE",
                    (reservation_id,),
                )
                if row is None:
                    raise ReservationNotFoundError(f"Reservation {reservation_id!r} not found")

                status = ReservationStatus(row["status"])
                if status == ReservationStatus.RELEASED:
                    self._commit()
                    return row_to_reservation(row)
                if status == ReservationStatus.SETTLED:
                    raise InvalidReservationStateError("Cannot release a settled reservation")

                pg_execute(
                    self._conn,
                    "UPDATE reservations SET status = %s, updated_at = %s WHERE id = %s",
                    (ReservationStatus.RELEASED.value, now_iso, reservation_id),
                )
                updated = pg_fetchone(
                    self._conn,
                    "SELECT * FROM reservations WHERE id = %s",
                    (reservation_id,),
                )
                assert updated is not None
                self._commit()
                return row_to_reservation(updated)
            except Exception:
                self._rollback()
                raise

    def _find_idempotent_transaction(
        self, agent_id: str, idempotency_key: str, fingerprint: str, payload_hash: str
    ) -> tuple[Transaction, Receipt] | None:
        existing = pg_fetchone(
            self._conn,
            "SELECT * FROM transactions WHERE agent_id = %s AND idempotency_key = %s",
            (agent_id, idempotency_key),
        )
        if existing is None:
            return None
        stored_hash = existing["payload_hash"]
        if (stored_hash and stored_hash != payload_hash) or (
            existing["request_fingerprint"] != fingerprint
        ):
            raise IdempotencyConflictError(
                f"Idempotency key {idempotency_key!r} reused with different payload"
            )
        tx = row_to_transaction(existing)
        return tx, receipt_from_tx(tx)

    def record_transaction(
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
        """Directly record an idempotent append-only transaction without prior reservation."""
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
        fingerprint = canonical_hash(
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

        with self._borrow_conn():
            self._begin()
            try:
                self._advisory_lock(agent_id, norm_currency, day_utc)
                existing = self._find_idempotent_transaction(
                    agent_id, idempotency_key, fingerprint, resolved_hash
                )
                if existing is not None:
                    self._commit()
                    return existing

                self._expire_stale_reservations(now_dt)
                self._assert_daily_cap(
                    agent_id, norm_currency, day_utc, amount_micros, daily_hard_cap_micros
                )
                tx_id = f"tx_{uuid.uuid4().hex}"
                receipt_hash = canonical_hash(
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
                row = self._insert_transaction(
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
                    fingerprint=fingerprint,
                    receipt_url=receipt_url,
                    receipt_hash=receipt_hash,
                    metadata=dict(metadata or {}),
                    day_utc=day_utc,
                    now_iso=now_iso,
                )
                self._commit()
                tx = row_to_transaction(row)
                return tx, receipt_from_tx(tx)
            except Exception:
                self._rollback()
                raise

    def get_daily_spend(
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
        with self._borrow_conn():
            self._begin()
            try:
                self._expire_stale_reservations(now_dt)
                settled, pending = self._committed_micros_for_day(
                    agent_id, norm_currency, target_day
                )
                self._commit()
            except Exception:
                self._rollback()
                raise
        return DailySpendSummary(
            agent_id=agent_id,
            currency=norm_currency,
            day_utc=target_day,
            settled_micros=settled,
            pending_micros=pending,
            total_committed_micros=settled + pending,
        )

    def list_transactions(
        self, agent_id: str | None = None, *, limit: int = 100
    ) -> list[Transaction]:
        """List immutable transactions ordered newest-first."""
        with self._borrow_conn():
            if agent_id is not None:
                rows = pg_fetchall(
                    self._conn,
                    "SELECT * FROM transactions WHERE agent_id = %s "
                    "ORDER BY created_at DESC LIMIT %s",
                    (agent_id, limit),
                )
            else:
                rows = pg_fetchall(
                    self._conn,
                    "SELECT * FROM transactions ORDER BY created_at DESC LIMIT %s",
                    (limit,),
                )
        return [row_to_transaction(r) for r in rows]

    def export_transactions_csv(self, agent_id: str | None = None) -> str:
        """Export transactions as RFC 4180 CSV for local auditability."""
        return export_transactions_to_csv(self.list_transactions(agent_id=agent_id, limit=100_000))

    def close(self) -> None:
        """Close the underlying PostgreSQL connection or pool."""
        with self._direct_lock:
            if self._direct_conn is not None:
                self._direct_conn.close()
            elif self._owns_pool and self._pool is not None:
                self._pool.close()

    def __enter__(self) -> PostgresLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
