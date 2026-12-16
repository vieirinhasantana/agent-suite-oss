"""Domain models for agent-suite-core-ledger."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


def compute_ledger_payload_hash(
    *,
    agent_id: str,
    amount_micros: int,
    currency: str,
    payee: str | None,
    protocol: str,
    policy_hash: str = "",
) -> str:
    """Compute canonical SHA-256 payload_hash for ledger reservations and transactions."""
    canonical: dict[str, Any] = {
        "agent_id": agent_id.strip(),
        "amount_micros": int(amount_micros),
        "currency": currency.strip().upper(),
        "payee": (payee or "").strip(),
        "protocol": protocol.strip().lower(),
    }
    if policy_hash.strip():
        canonical["policy_hash"] = policy_hash.strip()
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ReservationStatus(StrEnum):
    """Lifecycle states for budget reservations."""

    PENDING = "pending"
    APPROVED = "approved"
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
    payload_hash: str = ""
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
    payload_hash: str = ""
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
