"""Thread-safe SQLite sub-ledger with atomic BEGIN IMMEDIATE transactions."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, cast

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
from core_ledger.infrastructure.migrations import Migration, apply_sqlite_migrations
from core_ledger.infrastructure.sqlite_schema import (
    SCHEMA_SQL,
    SCHEMA_V2_STATEMENTS,
    canonical_hash,
    receipt_from_tx,
    row_to_reservation,
    row_to_transaction,
    to_epoch_us,
    to_iso,
    utc_now,
)


class SQLiteLedger:
    """Atomic local SQLite sub-ledger supporting reservations, settlements, and receipts."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self._db_path,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            apply_sqlite_migrations(
                self._conn,
                (
                    Migration(
                        version=1,
                        name="initial_ledger_schema",
                        statements=(SCHEMA_SQL,),
                    ),
                    Migration(
                        version=2,
                        name="payload_hash_and_scoped_idempotency",
                        statements=SCHEMA_V2_STATEMENTS,
                    ),
                ),
                scope="core_ledger",
            )

    def _begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _expire_stale_reservations(self, now_dt: datetime) -> int:
        cur = self._conn.execute(
            """
            UPDATE reservations
            SET status = ?, updated_at = ?
            WHERE status = ?
              AND expires_at_epoch_us IS NOT NULL
              AND expires_at_epoch_us <= ?
            """,
            (
                ReservationStatus.EXPIRED.value,
                to_iso(now_dt),
                ReservationStatus.PENDING.value,
                to_epoch_us(now_dt),
            ),
        )
        return int(cur.rowcount or 0)

    def expire_stale_reservations(self, *, now: datetime | None = None) -> int:
        """Mark expired pending reservations as EXPIRED and return the count updated."""
        now_dt = utc_now(now)
        with self._lock:
            self._begin_immediate()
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
        settled_row = self._conn.execute(
            """
            SELECT COALESCE(SUM(amount_micros), 0) AS total
            FROM transactions
            WHERE agent_id = ? AND currency = ? AND created_day_utc = ?
            """,
            (agent_id, currency, day_utc),
        ).fetchone()
        pending_row = self._conn.execute(
            """
            SELECT COALESCE(SUM(amount_micros), 0) AS total
            FROM reservations
            WHERE agent_id = ? AND currency = ? AND created_day_utc = ?
              AND status IN (?, ?)
            """,
            (
                agent_id,
                currency,
                day_utc,
                ReservationStatus.PENDING.value,
                ReservationStatus.APPROVED.value,
            ),
        ).fetchone()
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
        existing = self._conn.execute(
            "SELECT * FROM reservations WHERE agent_id = ? AND idempotency_key = ?",
            (agent_id, idempotency_key),
        ).fetchone()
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

        with self._lock:
            self._begin_immediate()
            try:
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
    ) -> sqlite3.Row:
        res_id = f"res_{uuid.uuid4().hex}"
        now_iso = to_iso(now_dt)
        exp_iso = to_iso(expires_at) if expires_at is not None else None
        exp_us = to_epoch_us(expires_at) if expires_at is not None else None
        self._conn.execute(
            """
            INSERT INTO reservations (
                id, agent_id, amount_micros, currency, status, idempotency_key,
                payload_hash, request_fingerprint, task_id, merchant, mandate_hash,
                expires_at, expires_at_epoch_us, created_day_utc, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        row = self._conn.execute(
            "SELECT * FROM reservations WHERE id = ?", (res_id,)
        ).fetchone()
        assert row is not None
        return cast(sqlite3.Row, row)

    def _handle_settled_reservation(
        self,
        row: sqlite3.Row,
        *,
        protocol: str,
        merchant: str | None,
        actual_amount_micros: int | None,
        payload_hash: str | None,
    ) -> tuple[Reservation, Transaction, Receipt]:
        tx_row = self._conn.execute(
            "SELECT * FROM transactions WHERE reservation_id = ?",
            (row["id"],),
        ).fetchone()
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

    def _validate_settle_amount(
        self, row: sqlite3.Row, actual_amount_micros: int | None
    ) -> int:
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
    ) -> sqlite3.Row:
        self._conn.execute(
            """
            INSERT INTO transactions (
                id, agent_id, reservation_id, mandate_id, mandate_hash, task_id,
                protocol, merchant, amount_micros, currency, idempotency_key,
                payload_hash, request_fingerprint, receipt_url, receipt_hash,
                metadata_json, created_day_utc, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        row = self._conn.execute(
            "SELECT * FROM transactions WHERE id = ?", (tx_id,)
        ).fetchone()
        assert row is not None
        return cast(sqlite3.Row, row)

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

        with self._lock:
            self._begin_immediate()
            try:
                row = self._conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone()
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
                    return row_to_reservation(row), existing_tx[0], existing_tx[1]

                status = ReservationStatus(row["status"])
                if status == ReservationStatus.SETTLED:
                    return self._handle_settled_reservation(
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
                    self._conn.execute(
                        "UPDATE reservations SET status = ?, updated_at = ? WHERE id = ?",
                        (ReservationStatus.EXPIRED.value, now_iso, reservation_id),
                    )
                    self._commit()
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

                self._conn.execute(
                    "UPDATE reservations SET status = ?, updated_at = ? WHERE id = ?",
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
                updated_res = self._conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone()
                self._commit()
                tx = row_to_transaction(tx_row)
                return row_to_reservation(updated_res), tx, receipt_from_tx(tx)
            except InvalidReservationStateError:
                if self._conn.in_transaction:
                    self._rollback()
                raise
            except Exception:
                self._rollback()
                raise

    def release(self, reservation_id: str, *, now: datetime | None = None) -> Reservation:
        """Release a pending reservation so its budget becomes available again."""
        now_iso = to_iso(utc_now(now))
        with self._lock:
            self._begin_immediate()
            try:
                row = self._conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone()
                if row is None:
                    raise ReservationNotFoundError(f"Reservation {reservation_id!r} not found")

                status = ReservationStatus(row["status"])
                if status == ReservationStatus.RELEASED:
                    self._commit()
                    return row_to_reservation(row)
                if status == ReservationStatus.SETTLED:
                    raise InvalidReservationStateError("Cannot release a settled reservation")

                self._conn.execute(
                    "UPDATE reservations SET status = ?, updated_at = ? WHERE id = ?",
                    (ReservationStatus.RELEASED.value, now_iso, reservation_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone()
                self._commit()
                return row_to_reservation(updated)
            except Exception:
                self._rollback()
                raise

    def _find_idempotent_transaction(
        self, agent_id: str, idempotency_key: str, fingerprint: str, payload_hash: str
    ) -> tuple[Transaction, Receipt] | None:
        existing = self._conn.execute(
            "SELECT * FROM transactions WHERE agent_id = ? AND idempotency_key = ?",
            (agent_id, idempotency_key),
        ).fetchone()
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

        with self._lock:
            self._begin_immediate()
            try:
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
        with self._lock:
            self._begin_immediate()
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
        with self._lock:
            if agent_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM transactions WHERE agent_id = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (agent_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM transactions ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [row_to_transaction(r) for r in rows]

    def export_transactions_csv(self, agent_id: str | None = None) -> str:
        """Export transactions as RFC 4180 CSV for local auditability."""
        return export_transactions_to_csv(self.list_transactions(agent_id=agent_id, limit=100_000))

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SQLiteLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
