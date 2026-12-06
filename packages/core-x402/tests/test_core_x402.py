"""Unit tests for agent-suite-core-x402."""

import httpx
import pytest
from core_x402 import (
    HEADER_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    InMemoryFacilitator,
    MaxAmountPolicyHook,
    PaymentRequirement,
    PaymentSettlementResult,
    X402Client,
    X402Middleware,
    X402PolicyDeniedError,
    X402RoutePrice,
    decode_header_payload,
    encode_header_payload,
)
from fastapi import FastAPI


def _build_paid_app(facilitator: InMemoryFacilitator, *, price_micros: int = 50_000) -> FastAPI:
    app = FastAPI()
    app.add_middleware(
        X402Middleware,
        routes=[
            X402RoutePrice(
                path="/paid/search",
                method="POST",
                amount_micros=price_micros,
                pay_to="wallet-merchant",
                description="Paid search query",
            )
        ],
        verifier=facilitator,
    )

    @app.post("/paid/search")
    async def paid_search(payload: dict[str, str]) -> dict[str, str]:
        return {"result": f"found:{payload['query']}"}

    @app.get("/free")
    async def free_endpoint() -> dict[str, str]:
        return {"ok": "free"}

    return app


def test_header_codec_round_trip() -> None:
    req = PaymentRequirement(
        amount_micros=50_000,
        pay_to="wallet-1",
        resource="/paid/search",
        description="Search",
    )
    encoded = encode_header_payload(req)
    decoded = decode_header_payload(encoded, PaymentRequirement)
    assert decoded == req


async def test_x402_middleware_and_client_flow() -> None:
    facilitator = InMemoryFacilitator(payer_address="wallet-buyer")
    app = _build_paid_app(facilitator, price_micros=50_000)
    transport = httpx.ASGITransport(app=app)

    # Free route passes through untouched
    async with X402Client(
        settler=facilitator,
        policy_hook=MaxAmountPolicyHook(max_amount_micros=100_000),
        transport=transport,
        base_url="http://testserver",
    ) as client:
        free_res = await client.get("/free")
        assert free_res.paid is False
        assert free_res.response.status_code == 200

    # Raw client without X-PAYMENT gets 402 with X-PAYMENT-REQUIRED
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as raw_client:
        unauth = await raw_client.post("/paid/search", json={"query": "ai"})
        assert unauth.status_code == 402
        assert HEADER_PAYMENT_REQUIRED in unauth.headers

    # X402Client authorizes, settles, retries once, and gets 200 + X-PAYMENT-RESPONSE
    async with X402Client(
        settler=facilitator,
        policy_hook=MaxAmountPolicyHook(max_amount_micros=100_000),
        transport=transport,
        base_url="http://testserver",
    ) as client:
        paid_res = await client.post("/paid/search", json={"query": "agents"})
        assert paid_res.paid is True
        assert paid_res.response.status_code == 200
        assert paid_res.response.json() == {"result": "found:agents"}
        assert HEADER_PAYMENT_RESPONSE in paid_res.response.headers
        settlement = decode_header_payload(
            paid_res.response.headers[HEADER_PAYMENT_RESPONSE],
            PaymentSettlementResult,
        )
        assert settlement.settled is True
        assert settlement.amount_micros == 50_000

        # Replaying the exact same proof must be rejected with 402
        assert paid_res.proof is not None
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as replay_client:
            replay_resp = await replay_client.post(
                "/paid/search",
                json={"query": "agents"},
                headers={HEADER_PAYMENT: encode_header_payload(paid_res.proof)},
            )
            assert replay_resp.status_code == 402


async def test_policy_hook_denies_over_budget_without_settling() -> None:
    class SpyFacilitator(InMemoryFacilitator):
        def __init__(self) -> None:
            super().__init__()
            self.settle_calls = 0

        async def settle(self, requirement: PaymentRequirement):  # type: ignore[override]
            self.settle_calls += 1
            return await super().settle(requirement)

    spy = SpyFacilitator()
    app = _build_paid_app(spy, price_micros=250_000)

    async with X402Client(
        settler=spy,
        policy_hook=MaxAmountPolicyHook(max_amount_micros=100_000),
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        with pytest.raises(X402PolicyDeniedError, match="exceeds limit"):
            await client.post("/paid/search", json={"query": "expensive"})

    assert spy.settle_calls == 0
