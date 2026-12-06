"""HTTP 402 (x402) wire models, header codecs, and exceptions."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, Field

HEADER_PAYMENT_REQUIRED = "X-PAYMENT-REQUIRED"
HEADER_PAYMENT = "X-PAYMENT"
HEADER_PAYMENT_RESPONSE = "X-PAYMENT-RESPONSE"


class X402Error(Exception):
    """Base error for x402 payment operations."""


class X402PolicyDeniedError(X402Error):
    """Raised when a payment requirement violates a local policy hook."""


class X402PaymentFailedError(X402Error):
    """Raised when settling or parsing an x402 payment fails."""


class PaymentRequirement(BaseModel):
    """Challenge payload returned in X-PAYMENT-REQUIRED on HTTP 402 responses."""

    scheme: str = "x402-exact"
    network: str = "base-sepolia"
    asset: str = "USDC"
    amount_micros: int = Field(ge=0)
    pay_to: str = Field(min_length=1)
    resource: str
    description: str = ""
    nonce: str = Field(default_factory=lambda: uuid.uuid4().hex)


class PaymentProof(BaseModel):
    """Payment proof submitted in X-PAYMENT on retried HTTP requests."""

    scheme: str = "x402-exact"
    network: str
    asset: str
    amount_micros: int = Field(ge=0)
    pay_to: str
    payer: str
    tx_hash: str
    nonce: str
    settled_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PaymentSettlementResult(BaseModel):
    """Verification/settlement receipt returned in X-PAYMENT-RESPONSE."""

    settled: bool
    tx_hash: str
    network: str
    asset: str
    amount_micros: int
    payer: str
    settled_at: datetime


def encode_header_payload(model: BaseModel) -> str:
    """Encode a Pydantic model as URL-safe base64 JSON for HTTP headers."""
    raw = model.model_dump_json().encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_header_payload[TModel: BaseModel](raw: str, model_cls: type[TModel]) -> TModel:
    """Decode a URL-safe base64 JSON header into the given Pydantic model class."""
    padded = raw + ("=" * (-len(raw) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        return model_cls.model_validate_json(decoded)
    except Exception as exc:
        raise X402PaymentFailedError(f"Invalid x402 header payload: {exc}") from exc
