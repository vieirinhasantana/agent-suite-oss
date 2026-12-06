"""AP2 Intent, Cart, and Payment mandate models, Ed25519 signing/verification, and chaining."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from core_auth import (
    AuthVerificationError,
    Ed25519KeyPair,
    PublicKeyInput,
    canonical_sha256,
    sign_jwt,
    verify_jwt,
)
from pydantic import BaseModel, Field


class MandateType(StrEnum):
    """AP2 mandate categories supported across A2A and payment flows."""

    INTENT = "intent"
    CART = "cart"
    PAYMENT = "payment"


class AP2MandatePayload(BaseModel):
    """Structured AP2 mandate payload signed with Ed25519."""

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
    """Signed AP2 mandate envelope containing payload, canonical hash, and EdDSA JWT."""

    payload: AP2MandatePayload
    hash: str
    jwt: str
    kid: str


def sign_mandate(
    payload: AP2MandatePayload,
    keypair: Ed25519KeyPair,
    *,
    issuer: str = "agent-suite-oss",
) -> SignedMandate:
    """Sign an AP2 mandate payload with the given Ed25519 keypair."""
    digest = payload.mandate_hash()
    claims = {
        "jti": payload.mandate_id,
        "iat": int(payload.issued_at.timestamp()),
        "exp": int(payload.expires_at.timestamp()),
        "mandate_hash": digest,
        "mandate": payload.model_dump(mode="json"),
    }
    token = sign_jwt(
        claims,
        keypair,
        issuer=issuer,
        subject=payload.agent_id,
        headers={"typ": "ap2+jwt"},
    )
    return SignedMandate(
        payload=payload,
        hash=digest,
        jwt=token,
        kid=keypair.key_id,
    )


def verify_mandate(
    token: str,
    public_key: PublicKeyInput,
    *,
    expected_type: MandateType | None = None,
    expected_agent_id: str | None = None,
    expected_issuer: str | None = None,
    expected_parent_hash: str | None = None,
) -> AP2MandatePayload:
    """Verify an AP2 mandate JWT, validate hash integrity, and return its payload."""
    claims = verify_jwt(token, public_key, expected_issuer=expected_issuer)
    raw_mandate = claims.get("mandate")
    if not isinstance(raw_mandate, dict):
        raise AuthVerificationError("Mandate claim missing or malformed")
    try:
        payload = AP2MandatePayload.model_validate(raw_mandate)
    except Exception as exc:
        raise AuthVerificationError(f"Invalid mandate payload: {exc}") from exc

    expected_hash = claims.get("mandate_hash")
    if expected_hash != payload.mandate_hash():
        raise AuthVerificationError("Mandate hash mismatch")

    if expected_type is not None and payload.mandate_type != expected_type:
        raise AuthVerificationError(
            f"Expected mandate_type={expected_type.value!r}, got {payload.mandate_type.value!r}"
        )
    if expected_agent_id is not None and payload.agent_id != expected_agent_id:
        raise AuthVerificationError(
            f"Expected agent_id={expected_agent_id!r}, got {payload.agent_id!r}"
        )
    if expected_parent_hash is not None and payload.parent_mandate_hash != expected_parent_hash:
        raise AuthVerificationError(
            f"Expected parent_mandate_hash={expected_parent_hash!r}, "
            f"got {payload.parent_mandate_hash!r}"
        )
    return payload


def create_intent_mandate(
    *,
    agent_id: str,
    max_amount_micros: int,
    currency: str,
    expires_at: datetime,
    mandate_id: str | None = None,
    merchant: str | None = None,
    allowed_domains: list[str] | None = None,
    task_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    issued_at: datetime | None = None,
) -> AP2MandatePayload:
    """Create an initial AP2 Intent Mandate authorizing future spend bounds."""
    return AP2MandatePayload(
        mandate_id=mandate_id or f"int_{uuid.uuid4().hex[:12]}",
        mandate_type=MandateType.INTENT,
        agent_id=agent_id,
        max_amount_micros=max_amount_micros,
        currency=currency.upper(),
        merchant=merchant,
        allowed_domains=list(allowed_domains or []),
        task_id=task_id,
        metadata=dict(metadata or {}),
        issued_at=issued_at or datetime.now(UTC),
        expires_at=expires_at,
    )


def _derive_child_mandate(
    parent: AP2MandatePayload,
    *,
    child_type: MandateType,
    mandate_id: str,
    max_amount_micros: int,
    currency: str | None,
    merchant: str | None,
    expires_at: datetime | None,
    allowed_domains: list[str] | None,
    task_id: str | None,
    metadata: dict[str, Any] | None,
    issued_at: datetime | None,
) -> AP2MandatePayload:
    resolved_currency = (currency or parent.currency).upper()
    if resolved_currency != parent.currency.upper():
        raise ValueError(
            f"Child mandate currency {resolved_currency!r} does not match "
            f"parent currency {parent.currency!r}"
        )
    if max_amount_micros > parent.max_amount_micros:
        raise ValueError(
            f"Child mandate amount {max_amount_micros} exceeds parent cap "
            f"{parent.max_amount_micros}"
        )
    child_expires = expires_at or parent.expires_at
    if child_expires > parent.expires_at:
        raise ValueError("Child mandate cannot outlive parent mandate")

    return AP2MandatePayload(
        mandate_id=mandate_id,
        mandate_type=child_type,
        agent_id=parent.agent_id,
        max_amount_micros=max_amount_micros,
        currency=resolved_currency,
        merchant=merchant if merchant is not None else parent.merchant,
        allowed_domains=(
            list(allowed_domains) if allowed_domains is not None else list(parent.allowed_domains)
        ),
        parent_mandate_hash=parent.mandate_hash(),
        task_id=task_id if task_id is not None else parent.task_id,
        metadata=dict(metadata or {}),
        issued_at=issued_at or datetime.now(UTC),
        expires_at=child_expires,
    )


def create_cart_mandate(
    parent_intent: AP2MandatePayload,
    *,
    max_amount_micros: int,
    currency: str | None = None,
    merchant: str | None = None,
    expires_at: datetime | None = None,
    mandate_id: str | None = None,
    allowed_domains: list[str] | None = None,
    task_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    issued_at: datetime | None = None,
) -> AP2MandatePayload:
    """Derive a Cart Mandate chained to a parent Intent Mandate."""
    if parent_intent.mandate_type != MandateType.INTENT:
        raise ValueError("Cart mandate must chain from an Intent mandate")
    return _derive_child_mandate(
        parent_intent,
        child_type=MandateType.CART,
        mandate_id=mandate_id or f"crt_{uuid.uuid4().hex[:12]}",
        max_amount_micros=max_amount_micros,
        currency=currency,
        merchant=merchant,
        expires_at=expires_at,
        allowed_domains=allowed_domains,
        task_id=task_id,
        metadata=metadata,
        issued_at=issued_at,
    )


def create_payment_mandate(
    parent: AP2MandatePayload,
    *,
    max_amount_micros: int,
    currency: str | None = None,
    merchant: str | None = None,
    expires_at: datetime | None = None,
    mandate_id: str | None = None,
    allowed_domains: list[str] | None = None,
    task_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    issued_at: datetime | None = None,
) -> AP2MandatePayload:
    """Derive a Payment Mandate chained to a parent Cart or Intent Mandate."""
    if parent.mandate_type not in (MandateType.INTENT, MandateType.CART):
        raise ValueError("Payment mandate must chain from an Intent or Cart mandate")
    return _derive_child_mandate(
        parent,
        child_type=MandateType.PAYMENT,
        mandate_id=mandate_id or f"pay_{uuid.uuid4().hex[:12]}",
        max_amount_micros=max_amount_micros,
        currency=currency,
        merchant=merchant,
        expires_at=expires_at,
        allowed_domains=allowed_domains,
        task_id=task_id,
        metadata=metadata,
        issued_at=issued_at,
    )
