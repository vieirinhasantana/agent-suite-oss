"""Thread-safe SQLite sub-ledger with atomic BEGIN IMMEDIATE transactions."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core_ledger.models import (
    DailySpendSummary,
    IdempotencyConflictError,
    InsufficientBudgetError,
    InvalidReservationStateError,
    Receipt,
    Reservation,
    ReservationNotFoundError,
    ReservationStatus,
    Transaction,
)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)


def _to_iso(dt: datetime) -> str:
    return _utc_now(dt).isoformat()


def _to_epoch_us(dt: datetime) -> int:
    utc_dt = _utc_now(dt)
    return int(utc_dt.timestamp() * 1_000_000)


def _canonical_hash(data: Any) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reservations (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                amount_micros INTEGER NOT NULL,
                currency TEXT NOT NULL,
                status TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                request_fingerprint TEXT NOT NULL,
                task_id TEXT,
                merchant TEXT,
                mandate_hash TEXT,
                expires_at TEXT,
                expires_at_epoch_us INTEGER,
                created_day_utc TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_reservations_agent_currency_day
                ON reservations (agent_id, currency, created_day_utc, status);

            CREATE TABLE IF NOT EXISTS transactions (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                reservation_id TEXT,
                mandate_id TEXT,
                mandate_hash TEXT,
                task_id TEXT,
                protocol TEXT NOT NULL,
                merchant TEXT NOT NULL,
                amount_micros INTEGER NOT NULL,
                currency TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                request_fingerprint TEXT NOT NULL,
                receipt_url TEXT,
                receipt_hash TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                created_day_utc TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_transactions_agent_currency_day
                ON transactions (agent_id, currency, created_day_utc);
            """
        )

    def _begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _expire_stale_reservations(self, now_dt: datetime) -> None:
        now_us = _to_epoch_us(now_dt)
        now_iso = _to_iso(now_dt)
        self._conn.execute(
            """
            UPDATE reservations
            SET status = ?, updated_at = ?
            WHERE status = ?
              AND expires_at_epoch_us IS NOT NULL
              AND expires_at_epoch_us <= ?
            """,
            (
                ReservationStatus.EXPIRED.value,
                now_iso,
                ReservationStatus.PENDING.value,
                now_us,
            ),
        )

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
            WHERE agent_id = ? AND currency = ? AND created_day_utc = ? AND status = ?
            """,
            (agent_id, currency, day_utc, ReservationStatus.PENDING.value),
        ).fetchone()
        return int(settled_row["total"]), int(pending_row["total"])

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> Reservation:
        return Reservation(
            id=row["id"],
            agent_id=row["agent_id"],
            amount_micros=row["amount_micros"],
            currency=row["currency"],
            status=ReservationStatus(row["status"]),
            idempotency_key=row["idempotency_key"],
            task_id=row["task_id"],
            merchant=row["merchant"],
            mandate_hash=row["mandate_hash"],
            expires_at=datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else None,
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _row_to_transaction(row: sqlite3.Row) -> Transaction:
        return Transaction(
            id=row["id"],
            agent_id=row["agent_id"],
            reservation_id=row["reservation_id"],
            mandate_id=row["mandate_id"],
            mandate_hash=row["mandate_hash"],
            task_id=row["task_id"],
            protocol=row["protocol"],
            merchant=row["merchant"],
            amount_micros=row["amount_micros"],
            currency=row["currency"],
            idempotency_key=row["idempotency_key"],
            receipt_url=row["receipt_url"],
            receipt_hash=row["receipt_hash"],
            metadata=json.loads(row["metadata_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _receipt_from_tx(tx: Transaction) -> Receipt:
        return Receipt(
            receipt_hash=tx.receipt_hash,
            transaction_id=tx.id,
            agent_id=tx.agent_id,
            protocol=tx.protocol,
            merchant=tx.merchant,
            amount_micros=tx.amount_micros,
            currency=tx.currency,
            issued_at=tx.created_at,
        )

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
    ) -> Reservation:
        """Atomically reserve funds against an agent's daily cap."""
        if amount_micros < 0:
            raise ValueError("amount_micros must be non-negative")
        norm_currency = currency.upper()
        now_dt = _utc_now(now)
        day_utc = now_dt.strftime("%Y-%m-%d")
        fingerprint = _canonical_hash(
            {
                "agent_id": agent_id,
                "amount_micros": amount_micros,
                "currency": norm_currency,
                "task_id": task_id,
                "merchant": merchant,
                "mandate_hash": mandate_hash,
            }
        )

        with self._lock:
            self._begin_immediate()
            try:
                existing = self._conn.execute(
                    "SELECT * FROM reservations WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != fingerprint:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} reused with different payload"
                        )
                    self._commit()
                    return self._row_to_reservation(existing)

                self._expire_stale_reservations(now_dt)

                if daily_hard_cap_micros is not None:
                    settled_micros, pending_micros = self._committed_micros_for_day(
                        agent_id, norm_currency, day_utc
                    )
                    projected = settled_micros + pending_micros + amount_micros
                    if projected > daily_hard_cap_micros:
                        raise InsufficientBudgetError(
                            f"Daily cap exceeded: committed={settled_micros + pending_micros}, "
                            f"requested={amount_micros}, cap={daily_hard_cap_micros}"
                        )

                res_id = f"res_{uuid.uuid4().hex}"
                now_iso = _to_iso(now_dt)
                exp_iso = _to_iso(expires_at) if expires_at is not None else None
                exp_us = _to_epoch_us(expires_at) if expires_at is not None else None

                self._conn.execute(
                    """
                    INSERT INTO reservations (
                        id, agent_id, amount_micros, currency, status, idempotency_key,
                        request_fingerprint, task_id, merchant, mandate_hash,
                        expires_at, expires_at_epoch_us, created_day_utc, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        res_id,
                        agent_id,
                        amount_micros,
                        norm_currency,
                        ReservationStatus.PENDING.value,
                        idempotency_key,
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
                self._commit()
                return self._row_to_reservation(row)
            except Exception:
                self._rollback()
                raise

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
    ) -> tuple[Reservation, Transaction, Receipt]:
        """Settle a pending reservation into an immutable transaction and receipt."""
        now_dt = _utc_now(now)
        now_iso = _to_iso(now_dt)
        now_us = _to_epoch_us(now_dt)

        with self._lock:
            self._begin_immediate()
            try:
                row = self._conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone()
                if row is None:
                    raise ReservationNotFoundError(f"Reservation {reservation_id!r} not found")

                status = ReservationStatus(row["status"])
                if status == ReservationStatus.SETTLED:
                    tx_row = self._conn.execute(
                        "SELECT * FROM transactions WHERE reservation_id = ?",
                        (reservation_id,),
                    ).fetchone()
                    if tx_row is None:
                        raise InvalidReservationStateError(
                            "Settled reservation missing transaction"
                        )
                    if (
                        actual_amount_micros is not None
                        and actual_amount_micros != tx_row["amount_micros"]
                    ):
                        raise IdempotencyConflictError(
                            "Reservation already settled with a different amount"
                        )
                    self._commit()
                    tx = self._row_to_transaction(tx_row)
                    return self._row_to_reservation(row), tx, self._receipt_from_tx(tx)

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

                settle_amount = (
                    actual_amount_micros
                    if actual_amount_micros is not None
                    else row["amount_micros"]
                )
                if settle_amount < 0:
                    raise ValueError("actual_amount_micros must be non-negative")
                if settle_amount > row["amount_micros"]:
                    raise InsufficientBudgetError(
                        f"Settlement amount {settle_amount} exceeds reserved {row['amount_micros']}"
                    )

                tx_id = f"tx_{uuid.uuid4().hex}"
                final_merchant = merchant or row["merchant"] or "unknown"
                final_mandate_hash = mandate_hash or row["mandate_hash"]
                tx_idem = f"settle:{reservation_id}"
                meta_dict = dict(metadata or {})
                receipt_hash = _canonical_hash(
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
                fingerprint = _canonical_hash(
                    {
                        "reservation_id": reservation_id,
                        "amount_micros": settle_amount,
                        "protocol": protocol,
                        "merchant": final_merchant,
                    }
                )
                day_utc = now_dt.strftime("%Y-%m-%d")

                self._conn.execute(
                    "UPDATE reservations SET status = ?, updated_at = ? WHERE id = ?",
                    (ReservationStatus.SETTLED.value, now_iso, reservation_id),
                )
                self._conn.execute(
                    """
                    INSERT INTO transactions (
                        id, agent_id, reservation_id, mandate_id, mandate_hash, task_id,
                        protocol, merchant, amount_micros, currency, idempotency_key,
                        request_fingerprint, receipt_url, receipt_hash, metadata_json,
                        created_day_utc, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tx_id,
                        row["agent_id"],
                        reservation_id,
                        mandate_id,
                        final_mandate_hash,
                        row["task_id"],
                        protocol,
                        final_merchant,
                        settle_amount,
                        row["currency"],
                        tx_idem,
                        fingerprint,
                        receipt_url,
                        receipt_hash,
                        json.dumps(meta_dict, sort_keys=True),
                        day_utc,
                        now_iso,
                    ),
                )
                updated_res = self._conn.execute(
                    "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
                ).fetchone()
                tx_row = self._conn.execute(
                    "SELECT * FROM transactions WHERE id = ?", (tx_id,)
                ).fetchone()
                self._commit()

                tx = self._row_to_transaction(tx_row)
                return self._row_to_reservation(updated_res), tx, self._receipt_from_tx(tx)
            except InvalidReservationStateError:
                if self._conn.in_transaction:
                    self._rollback()
                raise
            except Exception:
                self._rollback()
                raise

    def release(self, reservation_id: str, *, now: datetime | None = None) -> Reservation:
        """Release a pending reservation so its budget becomes available again."""
        now_iso = _to_iso(_utc_now(now))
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
                    return self._row_to_reservation(row)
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
                return self._row_to_reservation(updated)
            except Exception:
                self._rollback()
                raise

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
    ) -> tuple[Transaction, Receipt]:
        """Directly record an idempotent append-only transaction without prior reservation."""
        if amount_micros < 0:
            raise ValueError("amount_micros must be non-negative")
        norm_currency = currency.upper()
        now_dt = _utc_now(now)
        now_iso = _to_iso(now_dt)
        day_utc = now_dt.strftime("%Y-%m-%d")
        fingerprint = _canonical_hash(
            {
                "agent_id": agent_id,
                "protocol": protocol,
                "merchant": merchant,
                "amount_micros": amount_micros,
                "currency": norm_currency,
                "mandate_id": mandate_id,
                "mandate_hash": mandate_hash,
                "task_id": task_id,
            }
        )

        with self._lock:
            self._begin_immediate()
            try:
                existing = self._conn.execute(
                    "SELECT * FROM transactions WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != fingerprint:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} reused with different payload"
                        )
                    self._commit()
                    tx = self._row_to_transaction(existing)
                    return tx, self._receipt_from_tx(tx)

                self._expire_stale_reservations(now_dt)

                if daily_hard_cap_micros is not None:
                    settled_micros, pending_micros = self._committed_micros_for_day(
                        agent_id, norm_currency, day_utc
                    )
                    if settled_micros + pending_micros + amount_micros > daily_hard_cap_micros:
                        raise InsufficientBudgetError(
                            f"Daily cap exceeded: committed={settled_micros + pending_micros}, "
                            f"requested={amount_micros}, cap={daily_hard_cap_micros}"
                        )

                tx_id = f"tx_{uuid.uuid4().hex}"
                meta_dict = dict(metadata or {})
                receipt_hash = _canonical_hash(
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
                self._conn.execute(
                    """
                    INSERT INTO transactions (
                        id, agent_id, reservation_id, mandate_id, mandate_hash, task_id,
                        protocol, merchant, amount_micros, currency, idempotency_key,
                        request_fingerprint, receipt_url, receipt_hash, metadata_json,
                        created_day_utc, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tx_id,
                        agent_id,
                        None,
                        mandate_id,
                        mandate_hash,
                        task_id,
                        protocol,
                        merchant,
                        amount_micros,
                        norm_currency,
                        idempotency_key,
                        fingerprint,
                        receipt_url,
                        receipt_hash,
                        json.dumps(meta_dict, sort_keys=True),
                        day_utc,
                        now_iso,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM transactions WHERE id = ?", (tx_id,)
                ).fetchone()
                self._commit()
                tx = self._row_to_transaction(row)
                return tx, self._receipt_from_tx(tx)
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
        now_dt = _utc_now(now)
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
        return [self._row_to_transaction(r) for r in rows]

    def export_transactions_csv(self, agent_id: str | None = None) -> str:
        """Export transactions as RFC 4180 CSV for local auditability."""
        txs = self.list_transactions(agent_id=agent_id, limit=100_000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "agent_id",
                "reservation_id",
                "mandate_id",
                "mandate_hash",
                "task_id",
                "protocol",
                "merchant",
                "amount_micros",
                "currency",
                "idempotency_key",
                "receipt_url",
                "receipt_hash",
                "created_at",
            ]
        )
        for tx in txs:
            writer.writerow(
                [
                    tx.id,
                    tx.agent_id,
                    tx.reservation_id or "",
                    tx.mandate_id or "",
                    tx.mandate_hash or "",
                    tx.task_id or "",
                    tx.protocol,
                    tx.merchant,
                    tx.amount_micros,
                    tx.currency,
                    tx.idempotency_key,
                    tx.receipt_url or "",
                    tx.receipt_hash,
                    tx.created_at.isoformat(),
                ]
            )
        return buf.getvalue()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SQLiteLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
