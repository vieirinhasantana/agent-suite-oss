"""Facilitator adapters (local dev + pooled HTTP) implementing PaymentSettler & Verifier."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import httpx
from core_observability import trace_headers

from core_x402.domain.exceptions import X402PaymentFailedError
from core_x402.domain.models import (
    PaymentProof,
    PaymentRequirement,
    PaymentSettlementResult,
)
from core_x402.domain.ports import X402ReplayStore
from core_x402.infrastructure.replay_store import InMemoryX402ReplayStore


def _proof_matches_requirement(proof: PaymentProof, requirement: PaymentRequirement) -> bool:
    return (
        proof.scheme == requirement.scheme
        and proof.network == requirement.network
        and proof.asset == requirement.asset
        and proof.pay_to == requirement.pay_to
        and proof.amount_micros >= requirement.amount_micros
        and bool(proof.tx_hash)
        and bool(proof.nonce)
    )


class InMemoryFacilitator:
    """Local dev/test facilitator implementing both PaymentSettler and PaymentVerifier."""

    def __init__(
        self,
        *,
        payer_address: str = "local-dev-wallet",
        replay_store: X402ReplayStore | None = None,
    ) -> None:
        self.payer_address = payer_address
        self._replay_store: X402ReplayStore = replay_store or InMemoryX402ReplayStore()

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
        if not _proof_matches_requirement(proof, requirement):
            return None

        consumed = await asyncio.to_thread(
            self._replay_store.consume_payment,
            tx_hash=proof.tx_hash,
            nonce=proof.nonce,
        )
        if not consumed:
            return None

        return PaymentSettlementResult(
            settled=True,
            tx_hash=proof.tx_hash,
            network=proof.network,
            asset=proof.asset,
            amount_micros=proof.amount_micros,
            payer=proof.payer,
            settled_at=proof.settled_at,
        )


class HTTPFacilitatorClient:
    """Remote HTTP facilitator adapter calling /settle and /verify with pooled connections."""

    def __init__(
        self,
        facilitator_url: str,
        *,
        api_key: str | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
        replay_store: X402ReplayStore | None = None,
    ) -> None:
        self._base_url = facilitator_url.rstrip("/")
        self._api_key = api_key
        self._external_client = client
        self._transport = transport
        self._timeout = timeout
        self._replay_store = replay_store
        self._pooled_client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> HTTPFacilitatorClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        loop = asyncio.get_running_loop()
        if (
            self._pooled_client is None
            or self._pooled_client.is_closed
            or self._client_loop is not loop
        ):
            self._pooled_client = httpx.AsyncClient(
                transport=self._transport, timeout=self._timeout
            )
            self._client_loop = loop
        return self._pooled_client

    async def aclose(self) -> None:
        """Close the internally managed pooled AsyncClient if open."""
        if self._pooled_client is not None and not self._pooled_client.is_closed:
            await self._pooled_client.aclose()
        self._pooled_client = None
        self._client_loop = None

    def _headers(self) -> dict[str, str]:
        headers = trace_headers()
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _post(self, path: str, payload: dict[str, Any]) -> httpx.Response:
        url = f"{self._base_url}{path}"
        headers = self._headers()
        client = self._get_client()
        return await client.post(url, json=payload, headers=headers)

    async def settle(self, requirement: PaymentRequirement) -> PaymentProof:
        """Request remote settlement from POST /settle and parse PaymentProof."""
        try:
            resp = await self._post("/settle", requirement.model_dump(mode="json"))
        except httpx.HTTPError as exc:
            raise X402PaymentFailedError(f"Facilitator /settle failed: {exc}") from exc
        if not resp.is_success:
            raise X402PaymentFailedError(
                f"Facilitator /settle rejected payment ({resp.status_code}): {resp.text}"
            )
        return PaymentProof.model_validate(resp.json())

    async def verify(
        self, proof: PaymentProof, requirement: PaymentRequirement
    ) -> PaymentSettlementResult | None:
        """Verify proof remotely via POST /verify and enforce optional local replay protection."""
        if not _proof_matches_requirement(proof, requirement):
            return None

        try:
            resp = await self._post(
                "/verify",
                {
                    "proof": proof.model_dump(mode="json"),
                    "requirement": requirement.model_dump(mode="json"),
                },
            )
        except httpx.HTTPError:
            return None
        if not resp.is_success:
            return None

        result = PaymentSettlementResult.model_validate(resp.json())
        if not result.settled:
            return None
        if self._replay_store is not None:
            consumed = await asyncio.to_thread(
                self._replay_store.consume_payment,
                tx_hash=proof.tx_hash,
                nonce=proof.nonce,
            )
            if not consumed:
                return None
        return result
