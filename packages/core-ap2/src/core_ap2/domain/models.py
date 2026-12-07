"""Pure AP2 domain models and mandate chaining rules."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from core_auth import canonical_sha256
from pydantic import BaseModel, Field


class MandateType(StrEnum):
    """AP2 mandate categories supported across A2A and payment flows."""

    INTENT = "intent"
    CART = "cart"
    PAYMENT = "payment"


class AP2MandatePayload(BaseModel):
    """Structured AP2 mandate payload signed with post-quantum ML-DSA-65."""

    mandate_id: str = Field(min_length=1)
    mandate_type: MandateType
    agent_id: str = Field(min_length=1)
    max_amount_micros: int = Field(ge=0)
    currency: str = Field(min_length=1)
    merchant: str | None = None
    allowed_domains: list[str] = Field(default_factory=list)
    parent_mandate_hash: str | None = None
    task_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    issued_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime

    def mandate_hash(self) -> str:
        """Return a deterministic SHA-256 hash over the canonical JSON mandate."""
        return canonical_sha256(self.model_dump(mode="json"))


class SignedMandate(BaseModel):
    """Signed AP2 mandate envelope containing payload, canonical hash, and ML-DSA-65 JWT."""

    payload: AP2MandatePayload
    hash: str
    jwt: str
    kid: str
