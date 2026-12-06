"""Pluggable x402 verifier, settler, and policy hook protocols with local OSS defaults."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from core_x402.models import (
    PaymentProof,
    PaymentRequirement,
    PaymentSettlementResult,
    X402PolicyDeniedError,
)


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


class InMemoryFacilitator:
    """Local dev/test facilitator implementing both PaymentSettler and PaymentVerifier."""

    def __init__(self, *, payer_address: str = "local-dev-wallet") -> None:
        self.payer_address = payer_address
        self._lock = threading.RLock()
        self._used_tx_hashes: set[str] = set()
        self._used_nonces: set[str] = set()

    async def settle(self, requirement: PaymentRequirement) -> PaymentProof:
        """Produce a local PaymentProof satisfying the challenge requirement."""
        return PaymentProof(
            scheme=requirement.scheme,
            network=requirement.network,
            asset=requirement.asset,
            amount_micros=requirement.amount_micros,
            pay_to=requirement.pay_to,
            payer=self.payer_address,
            tx_hash=f"0x{uuid.uuid4().hex}",
            nonce=requirement.nonce,
            settled_at=datetime.now(UTC),
        )

    async def verify(
        self, proof: PaymentProof, requirement: PaymentRequirement
    ) -> PaymentSettlementResult | None:
        """Verify proof parameters and enforce single-use replay protection."""
        if proof.scheme != requirement.scheme:
            return None
        if proof.network != requirement.network or proof.asset != requirement.asset:
            return None
        if proof.pay_to != requirement.pay_to:
            return None
        if proof.amount_micros < requirement.amount_micros:
            return None
        if not proof.tx_hash or not proof.nonce:
            return None

        with self._lock:
            if proof.tx_hash in self._used_tx_hashes or proof.nonce in self._used_nonces:
                return None
            self._used_tx_hashes.add(proof.tx_hash)
            self._used_nonces.add(proof.nonce)

        return PaymentSettlementResult(
            settled=True,
            tx_hash=proof.tx_hash,
            network=proof.network,
            asset=proof.asset,
            amount_micros=proof.amount_micros,
            payer=proof.payer,
            settled_at=proof.settled_at,
        )


class MaxAmountPolicyHook:
    """Deterministic pre-payment guard capping micro-units, asset, and network."""

    def __init__(
        self,
        *,
        max_amount_micros: int,
        allowed_assets: set[str] | None = None,
        allowed_networks: set[str] | None = None,
    ) -> None:
        self.max_amount_micros = max_amount_micros
        self.allowed_assets = {a.upper() for a in allowed_assets} if allowed_assets else None
        self.allowed_networks = allowed_networks

    async def authorize(self, requirement: PaymentRequirement, url: str) -> None:
        """Raise X402PolicyDeniedError if the challenge exceeds configured limits."""
        if requirement.amount_micros > self.max_amount_micros:
            raise X402PolicyDeniedError(
                f"Price {requirement.amount_micros} micros exceeds limit "
                f"{self.max_amount_micros} micros for {url}"
            )
        if (
            self.allowed_assets is not None
            and requirement.asset.upper() not in self.allowed_assets
        ):
            raise X402PolicyDeniedError(f"Asset {requirement.asset!r} is not allowed")
        if (
            self.allowed_networks is not None
            and requirement.network not in self.allowed_networks
        ):
            raise X402PolicyDeniedError(f"Network {requirement.network!r} is not allowed")
