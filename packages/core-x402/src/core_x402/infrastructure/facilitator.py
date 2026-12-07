"""Local OSS facilitator adapter implementing PaymentSettler and PaymentVerifier."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime

from core_x402.domain.models import (
    PaymentProof,
    PaymentRequirement,
    PaymentSettlementResult,
)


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
        if (
            proof.scheme != requirement.scheme
            or proof.network != requirement.network
            or proof.asset != requirement.asset
            or proof.pay_to != requirement.pay_to
            or proof.amount_micros < requirement.amount_micros
            or not proof.tx_hash
            or not proof.nonce
        ):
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
