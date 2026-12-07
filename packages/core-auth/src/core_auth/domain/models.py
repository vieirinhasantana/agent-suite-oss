"""Verifiable trust attestation domain models."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field


class TrustAttestationPayload(BaseModel):
    """Claims describing a verifiable evaluation badge for an agent."""

    attestation_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    agent_card_hash: str = Field(min_length=1)
    suite_id: str = Field(min_length=1)
    level: str = Field(min_length=1)
    score: float = Field(ge=0.0, le=100.0)
    issuer: str = "agent-suite-oss"
    issued_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime
