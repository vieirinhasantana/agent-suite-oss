"""Pydantic models and domain exceptions for core-ledger."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class LedgerError(Exception):
    """Base error for ledger operations."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency_key is reused with different parameters."""


class InsufficientBudgetError(LedgerError):
    """Raised when a reservation or transaction exceeds available budget."""


class ReservationNotFoundError(LedgerError):
    """Raised when a reservation ID does not exist."""


class InvalidReservationStateError(LedgerError):
    """Raised when a reservation cannot transition from its current state."""


class ReservationStatus(StrEnum):
    """Lifecycle states for budget reservations."""

    PENDING = "pending"
    SETTLED = "settled"
    RELEASED = "released"
    EXPIRED = "expired"


class Reservation(BaseModel):
    """Reserved spend hold against an agent's daily budget."""

    id: str
    agent_id: str
    amount_micros: int = Field(ge=0)
    currency: str
    status: ReservationStatus
    idempotency_key: str
    task_id: str | None = None
    merchant: str | None = None
    mandate_hash: str | None = None
    expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class Transaction(BaseModel):
    """Immutable append-only settled spend record."""

    id: str
    agent_id: str
    reservation_id: str | None = None
    mandate_id: str | None = None
    mandate_hash: str | None = None
    task_id: str | None = None
    protocol: str
    merchant: str
    amount_micros: int = Field(ge=0)
    currency: str
    idempotency_key: str
    receipt_url: str | None = None
    receipt_hash: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class Receipt(BaseModel):
    """Deterministic cryptographic receipt summary for a settled transaction."""

    receipt_hash: str
    transaction_id: str
    agent_id: str
    protocol: str
    merchant: str
    amount_micros: int
    currency: str
    issued_at: datetime


class DailySpendSummary(BaseModel):
    """Aggregated daily spend breakdown for an agent and currency."""

    agent_id: str
    currency: str
    day_utc: str
    settled_micros: int
    pending_micros: int
    total_committed_micros: int
