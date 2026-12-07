"""Domain ports (protocols) for x402 payment verification, settlement, policy, and replay."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from core_x402.domain.models import PaymentProof, PaymentRequirement, PaymentSettlementResult


@runtime_checkable
class PaymentVerifier(Protocol):
    """Server-side verifier validating an incoming PaymentProof."""

    async def verify(
        self, proof: PaymentProof, requirement: PaymentRequirement
    ) -> PaymentSettlementResult | None: ...


@runtime_checkable
class PaymentSettler(Protocol):
    """Client-side settler producing a PaymentProof for a PaymentRequirement."""

    async def settle(self, requirement: PaymentRequirement) -> PaymentProof: ...


@runtime_checkable
class PaymentPolicyHook(Protocol):
    """Pre-payment policy check run outside the LLM before settling a 402 challenge."""

    async def authorize(self, requirement: PaymentRequirement, url: str) -> None: ...


@runtime_checkable
class X402ReplayStore(Protocol):
    """Persistent or in-memory store tracking issued challenges and consumed payments."""

    def issue_challenge(
        self,
        nonce: str,
        *,
        resource: str,
        amount_micros: int,
        expires_at: datetime | None = None,
    ) -> None: ...

    def consume_payment(
        self,
        *,
        tx_hash: str,
        nonce: str,
        require_issued_nonce: bool = False,
        now: datetime | None = None,
    ) -> bool: ...

    def close(self) -> None: ...
