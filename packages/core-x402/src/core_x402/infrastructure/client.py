"""Async httpx client handling HTTP 402 challenges with W3C trace propagation."""

from __future__ import annotations

from dataclasses import dataclass
from types import TracebackType
from typing import Any

import httpx
from core_observability import trace_headers

from core_x402.domain.exceptions import X402PaymentFailedError
from core_x402.domain.models import (
    HEADER_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    PaymentProof,
    PaymentRequirement,
    decode_header_payload,
    encode_header_payload,
)
from core_x402.domain.ports import PaymentPolicyHook, PaymentSettler


def _with_trace_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    merged = trace_headers()
    if headers:
        merged.update({str(k): str(v) for k, v in headers.items()})
    return merged


@dataclass(slots=True)
class X402Response:
    """Result returned by X402Client including optional settlement details."""

    response: httpx.Response
    paid: bool
    requirement: PaymentRequirement | None = None
    proof: PaymentProof | None = None


class X402Client:
    """HTTP client wrapper that validates 402 challenges via a policy hook and retries once."""

    def __init__(
        self,
        *,
        settler: PaymentSettler,
        policy_hook: PaymentPolicyHook | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = "",
        timeout: float = 10.0,
    ) -> None:
        self._settler = settler
        self._policy_hook = policy_hook
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            base_url=base_url,
            timeout=timeout,
        )

    async def __aenter__(self) -> X402Client:
        if self._owns_client:
            await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._owns_client:
            await self._client.__aexit__(exc_type, exc_val, exc_tb)

    async def request(self, method: str, url: str, **kwargs: Any) -> X402Response:
        """Send an HTTP request and settle a 402 challenge if authorized by policy_hook."""
        base_headers = _with_trace_headers(kwargs.pop("headers", None))
        initial = await self._client.request(method, url, headers=base_headers, **kwargs)
        if initial.status_code != 402:
            return X402Response(response=initial, paid=False)

        raw_req = initial.headers.get(HEADER_PAYMENT_REQUIRED)
        if not raw_req:
            raise X402PaymentFailedError(
                f"HTTP 402 from {initial.url} did not include {HEADER_PAYMENT_REQUIRED} header"
            )

        requirement = decode_header_payload(raw_req, PaymentRequirement)
        if self._policy_hook is not None:
            await self._policy_hook.authorize(requirement, str(initial.url))

        proof = await self._settler.settle(requirement)

        retry_headers = dict(base_headers)
        retry_headers[HEADER_PAYMENT] = encode_header_payload(proof)
        retried = await self._client.request(method, url, headers=retry_headers, **kwargs)
        return X402Response(
            response=retried,
            paid=True,
            requirement=requirement,
            proof=proof,
        )

    async def get(self, url: str, **kwargs: Any) -> X402Response:
        """Issue an HTTP GET request with x402 handling."""
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> X402Response:
        """Issue an HTTP POST request with x402 handling."""
        return await self.request("POST", url, **kwargs)
