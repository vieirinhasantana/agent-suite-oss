"""SQLite schema DDL and row/timestamp mapping helpers for core-ledger."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from core_ledger.domain.models import Receipt, Reservation, ReservationStatus, Transaction

SCHEMA_SQL = """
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

SCHEMA_V2_STATEMENTS: tuple[str, ...] = (
    "DROP INDEX IF EXISTS idx_reservations_agent_currency_day",
    "DROP INDEX IF EXISTS idx_transactions_agent_currency_day",
    "ALTER TABLE reservations RENAME TO reservations_legacy_v1",
    """
    CREATE TABLE reservations (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        amount_micros INTEGER NOT NULL,
        currency TEXT NOT NULL,
        status TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        payload_hash TEXT NOT NULL DEFAULT '',
        request_fingerprint TEXT NOT NULL,
        task_id TEXT,
        merchant TEXT,
        mandate_hash TEXT,
        expires_at TEXT,
        expires_at_epoch_us INTEGER,
        created_day_utc TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (agent_id, idempotency_key)
    )
    """,
    """
    INSERT INTO reservations (
        id, agent_id, amount_micros, currency, status, idempotency_key,
        payload_hash, request_fingerprint, task_id, merchant, mandate_hash,
        expires_at, expires_at_epoch_us, created_day_utc, created_at, updated_at
    )
    SELECT
        id, agent_id, amount_micros, currency, status, idempotency_key,
        '', request_fingerprint, task_id, merchant, mandate_hash,
        expires_at, expires_at_epoch_us, created_day_utc, created_at, updated_at
    FROM reservations_legacy_v1
    """,
    "DROP TABLE reservations_legacy_v1",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_reservations_agent_idempotency
        ON reservations (agent_id, idempotency_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reservations_agent_currency_day
        ON reservations (agent_id, currency, created_day_utc, status)
    """,
    "ALTER TABLE transactions RENAME TO transactions_legacy_v1",
    """
    CREATE TABLE transactions (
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
        idempotency_key TEXT NOT NULL,
        payload_hash TEXT NOT NULL DEFAULT '',
        request_fingerprint TEXT NOT NULL,
        receipt_url TEXT,
        receipt_hash TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        created_day_utc TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (agent_id, idempotency_key)
    )
    """,
    """
    INSERT INTO transactions (
        id, agent_id, reservation_id, mandate_id, mandate_hash, task_id, protocol,
        merchant, amount_micros, currency, idempotency_key, payload_hash,
        request_fingerprint, receipt_url, receipt_hash, metadata_json,
        created_day_utc, created_at
    )
    SELECT
        id, agent_id, reservation_id, mandate_id, mandate_hash, task_id, protocol,
        merchant, amount_micros, currency, idempotency_key, '',
        request_fingerprint, receipt_url, receipt_hash, metadata_json,
        created_day_utc, created_at
    FROM transactions_legacy_v1
    """,
    "DROP TABLE transactions_legacy_v1",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_transactions_agent_idempotency
        ON transactions (agent_id, idempotency_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_transactions_agent_currency_day
        ON transactions (agent_id, currency, created_day_utc)
    """,
)


def utc_now(now: datetime | None = None) -> datetime:
    """Normalize a datetime to UTC or return the current UTC timestamp."""
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)


def to_iso(dt: datetime) -> str:
    """Format a datetime as an ISO-8601 UTC string."""
    return utc_now(dt).isoformat()


def to_epoch_us(dt: datetime) -> int:
    """Convert a datetime to integer microseconds since Unix epoch."""
    return int(utc_now(dt).timestamp() * 1_000_000)


def canonical_hash(data: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def row_to_reservation(row: sqlite3.Row | Mapping[str, Any]) -> Reservation:
    """Map a SQLite reservations row to a Reservation domain model."""
    return Reservation(
        id=row["id"],
        agent_id=row["agent_id"],
        amount_micros=row["amount_micros"],
        currency=row["currency"],
        status=ReservationStatus(row["status"]),
        idempotency_key=row["idempotency_key"],
        payload_hash=row["payload_hash"],
        task_id=row["task_id"],
        merchant=row["merchant"],
        mandate_hash=row["mandate_hash"],
        expires_at=datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else None,
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def row_to_transaction(row: sqlite3.Row | Mapping[str, Any]) -> Transaction:
    """Map a SQLite transactions row to a Transaction domain model."""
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
        payload_hash=row["payload_hash"],
        receipt_url=row["receipt_url"],
        receipt_hash=row["receipt_hash"],
        metadata=json.loads(row["metadata_json"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def receipt_from_tx(tx: Transaction) -> Receipt:
    """Build a Receipt summary model from a settled Transaction."""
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
