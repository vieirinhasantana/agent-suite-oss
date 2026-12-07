"""Pure ASGI HTTP 402 Payment Required middleware."""

from __future__ import annotations

import json
from collections.abc import Sequence

from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core_x402.domain.exceptions import X402PaymentFailedError
from core_x402.domain.models import (
    HEADER_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    PaymentProof,
    PaymentRequirement,
    decode_header_payload,
    encode_header_payload,
)
from core_x402.domain.ports import PaymentVerifier


class X402RoutePrice(BaseModel):
    """Pricing rule protecting a specific HTTP method and path."""

    path: str
    method: str = "POST"
    amount_micros: int = Field(ge=0)
    pay_to: str = Field(min_length=1)
    asset: str = "USDC"
    network: str = "base-sepolia"
    description: str = ""


class X402Middleware:
    """Pure ASGI middleware enforcing x402 payment on configured routes."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: Sequence[X402RoutePrice],
        verifier: PaymentVerifier,
    ) -> None:
        self.app = app
        self.verifier = verifier
        self._route_map: dict[tuple[str, str], X402RoutePrice] = {
            (r.method.upper(), r.path): r for r in routes
        }

    @staticmethod
    async def _send_402(
        send: Send, requirement: PaymentRequirement, detail: str
    ) -> None:
        encoded = encode_header_payload(requirement)
        body = json.dumps(
            {
                "error": "payment_required",
                "detail": detail,
                "requirement": requirement.model_dump(mode="json"),
            }
        ).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (HEADER_PAYMENT_REQUIRED.lower().encode("latin-1"), encoded.encode("latin-1")),
        ]
        await send({"type": "http.response.start", "status": 402, "headers": headers})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        rule = self._route_map.get((method, path))
        if rule is None:
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        raw_payment = headers.get(HEADER_PAYMENT.lower())
        challenge = PaymentRequirement(
            network=rule.network,
            asset=rule.asset,
            amount_micros=rule.amount_micros,
            pay_to=rule.pay_to,
            resource=path,
            description=rule.description,
        )

        if not raw_payment:
            await self._send_402(send, challenge, "Missing X-PAYMENT header")
            return

        try:
            proof = decode_header_payload(raw_payment, PaymentProof)
        except X402PaymentFailedError as exc:
            await self._send_402(send, challenge, str(exc))
            return

        verify_req = challenge.model_copy(update={"nonce": proof.nonce})
        settlement = await self.verifier.verify(proof, verify_req)
        if settlement is None or not settlement.settled:
            await self._send_402(send, challenge, "Payment verification failed or replayed")
            return

        receipt_header = (
            HEADER_PAYMENT_RESPONSE.lower().encode("latin-1"),
            encode_header_payload(settlement).encode("latin-1"),
        )

        async def send_with_receipt(message: Message) -> None:
            if message["type"] == "http.response.start":
                msg_headers = list(message.get("headers", []))
                msg_headers.append(receipt_header)
                message = {**message, "headers": msg_headers}
            await send(message)

        await self.app(scope, receive, send_with_receipt)
