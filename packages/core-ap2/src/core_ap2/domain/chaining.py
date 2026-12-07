"""AP2 mandate derivation and cryptographic parent-hash chaining."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from core_ap2.domain.models import AP2MandatePayload, MandateType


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

    domains = list(allowed_domains) if allowed_domains is not None else list(parent.allowed_domains)
    return AP2MandatePayload(
        mandate_id=mandate_id,
        mandate_type=child_type,
        agent_id=parent.agent_id,
        max_amount_micros=max_amount_micros,
        currency=resolved_currency,
        merchant=merchant if merchant is not None else parent.merchant,
        allowed_domains=domains,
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
