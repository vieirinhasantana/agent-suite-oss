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



async def test_http_facilitator_strict_nonce_sqlite_replay_and_path_templates(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from core_x402 import (
        HTTPFacilitatorClient,
        PaymentProof,
        PaymentSettlementResult,
        SQLiteX402ReplayStore,
        create_x402_replay_store,
    )

    assert isinstance(create_x402_replay_store(tmp_path / "x402_factory.db"), SQLiteX402ReplayStore)
    replay_store = SQLiteX402ReplayStore(tmp_path / "x402_replay.db")

    # Mock remote HTTP facilitator (/settle and /verify)
    def fac_handler(request: httpx.Request) -> httpx.Response:
        import json

        data = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/settle":
            return httpx.Response(
                200,
                json={
                    "scheme": data["scheme"],
                    "network": data["network"],
                    "asset": data["asset"],
                    "amount_micros": data["amount_micros"],
                    "pay_to": data["pay_to"],
                    "payer": "remote-wallet",
                    "tx_hash": f"0xremote_{data['nonce']}",
                    "nonce": data["nonce"],
                    "settled_at": datetime.now(UTC).isoformat(),
                },
            )
        if request.url.path == "/verify":
            proof = data["proof"]
            return httpx.Response(
                200,
                json=PaymentSettlementResult(
                    settled=True,
                    tx_hash=proof["tx_hash"],
                    network=proof["network"],
                    asset=proof["asset"],
                    amount_micros=proof["amount_micros"],
                    payer=proof["payer"],
                    settled_at=datetime.now(UTC),
                ).model_dump(mode="json"),
            )
        return httpx.Response(404)

    http_fac = HTTPFacilitatorClient(
        "https://facilitator.example",
        api_key="fac-secret",
        transport=httpx.MockTransport(fac_handler),
    )

    app = FastAPI()
    app.add_middleware(
        X402Middleware,
        routes=[
            X402RoutePrice(
                path="/items/{item_id}",
                method="POST",
                amount_micros=25_000,
                pay_to="merchant-wallet",
            ),
            X402RoutePrice(
                path="/metered/*",
                method="GET",
                amount_micros=10_000,
                pay_to="merchant-wallet",
            ),
        ],
        verifier=http_fac,
        replay_store=replay_store,
        strict_nonce=True,
    )

    @app.post("/items/{item_id}")
    async def buy_item(item_id: str) -> dict[str, str]:
        return {"item_id": item_id}

    @app.get("/metered/{rest:path}")
    async def metered_get(rest: str) -> dict[str, str]:
        return {"rest": rest}

    transport = httpx.ASGITransport(app=app)
    async with X402Client(settler=http_fac, transport=transport, base_url="http://testserver") as c:
        res1 = await c.post("/items/widget-42")
        assert res1.paid is True
        assert res1.response.status_code == 200
        assert res1.response.json() == {"item_id": "widget-42"}

        res2 = await c.get("/metered/v1/stream")
        assert res2.paid is True
        assert res2.response.status_code == 200
        assert res2.response.json() == {"rest": "v1/stream"}

    # Fabricated nonce must be rejected under strict_nonce=True
    forged = PaymentProof(
        scheme="exact",
        network="base-sepolia",
        asset="USDC",
        amount_micros=25_000,
        pay_to="merchant-wallet",
        payer="attacker",
        tx_hash="0xforged_1",
        nonce="not-issued-by-server",
        settled_at=datetime.now(UTC),
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as raw:
        rej = await raw.post(
            "/items/widget-42",
            headers={HEADER_PAYMENT: encode_header_payload(forged)},
        )
        assert rej.status_code == 402
    replay_store.close()


async def test_x402_v1_json_and_v2_header_presigning_price_and_domain_validation() -> None:
    import base64
    import json

    from core_x402 import (
        HEADER_PAYMENT_REQUIRED_V2,
        AllowedDomainsPolicyHook,
        CompositePolicyHook,
        MaxAmountPolicyHook,
        PaymentProof,
        parse_x402_payment_requirement,
    )

    payee_ok = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
    usdc_sepolia = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"

    class _SpySettler(InMemoryFacilitator):
        def __init__(self) -> None:
            super().__init__(payer_address="buyer-wallet")
            self.calls: list[PaymentRequirement] = []

        async def settle(self, requirement: PaymentRequirement) -> PaymentProof:
            self.calls.append(requirement)
            return await super().settle(requirement)

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://verified.vendor.example/v1/expensive-v1":
            return httpx.Response(
                402,
                json={
                    "x402Version": 1,
                    "accepts": [
                        {
                            "scheme": "exact",
                            "network": "base-sepolia",
                            "maxAmountRequired": "50000000",
                            "resource": url,
                            "payTo": payee_ok,
                            "asset": usdc_sepolia,
                        }
                    ],
                },
            )
        if url == "https://verified.vendor.example/v1/expensive-v2":
            v2_raw = json.dumps(
                {
                    "x402Version": 2,
                    "accepts": [
                        {
                            "scheme": "exact",
                            "network": "eip155:84532",
                            "amount": "30000000",
                            "payTo": payee_ok,
                            "asset": usdc_sepolia,
                        }
                    ],
                }
            ).encode("utf-8")
            hdr = base64.b64encode(v2_raw).decode("ascii")
            return httpx.Response(402, headers={HEADER_PAYMENT_REQUIRED_V2: hdr})
        if url == "https://untrusted.vendor.example/v1/cheap":
            return httpx.Response(
                402,
                json={
                    "x402Version": 1,
                    "accepts": [
                        {
                            "scheme": "exact",
                            "network": "base-sepolia",
                            "maxAmountRequired": "10000",
                            "payTo": payee_ok,
                            "asset": usdc_sepolia,
                        }
                    ],
                },
            )
        if url == "https://verified.vendor.example/v1/cheap":
            if request.headers.get(HEADER_PAYMENT):
                return httpx.Response(200, json={"data": "ok"})
            return httpx.Response(
                402,
                json={
                    "x402Version": 1,
                    "accepts": [
                        {
                            "scheme": "exact",
                            "network": "base-sepolia",
                            "maxAmountRequired": "250000",
                            "payTo": payee_ok,
                            "asset": usdc_sepolia,
                        }
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as raw:
        probe = await raw.get("https://verified.vendor.example/v1/expensive-v2")
        parsed = parse_x402_payment_requirement(probe)
        assert parsed.amount_micros == 30_000_000
        assert parsed.asset == "USDC"
        assert parsed.network == "base-sepolia"
        assert parsed.pay_to == payee_ok

    spy = _SpySettler()
    policy = CompositePolicyHook(
        [
            AllowedDomainsPolicyHook(["verified.vendor.example"]),
            MaxAmountPolicyHook(max_amount_micros=1_000_000, allowed_assets={"USDC"}),
        ]
    )
    async with X402Client(settler=spy, policy_hook=policy, transport=transport) as client:
        with pytest.raises(X402PolicyDeniedError, match="amount_micros=50000000"):
            await client.get("https://verified.vendor.example/v1/expensive-v1")
        with pytest.raises(X402PolicyDeniedError, match="amount_micros=30000000"):
            await client.get("https://verified.vendor.example/v1/expensive-v2")
        with pytest.raises(X402PolicyDeniedError, match="allowed_domains"):
            await client.get("https://untrusted.vendor.example/v1/cheap")
        assert len(spy.calls) == 0

        ok = await client.get("https://verified.vendor.example/v1/cheap")
        assert ok.paid is True
        assert ok.response.status_code == 200
        assert len(spy.calls) == 1
        assert spy.calls[0].amount_micros == 250_000
