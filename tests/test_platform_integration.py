"""Cross-package integration tests for the core agent-suite-oss libraries."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from core_a2a import A2AServer, TaskEnvelope, TaskRecord, TaskState
from core_ap2 import AP2MandatePayload, MandateType, sign_mandate, verify_mandate
from core_auth import (
    MLDSAKeyPair,
    TrustAttestationPayload,
    canonical_sha256,
    sign_attestation,
    verify_attestation,
)
from core_ledger import SQLiteLedger, to_micros
from core_mcp import DualTransportMCPServer, create_dual_protocol_app, get_current_auth
from core_x402 import (
    HEADER_PAYMENT_RESPONSE,
    InMemoryFacilitator,
    MaxAmountPolicyHook,
    PaymentSettlementResult,
    X402Client,
    X402Middleware,
    X402RoutePrice,
    decode_header_payload,
)


def test_core_packages_have_no_product_coupling() -> None:
    import sys

    oss_root = Path(__file__).resolve().parent.parent
    packages_dir = oss_root / "packages"
    allowed_top_pkgs = set(sys.stdlib_module_names) | {
        "core_auth",
        "core_ap2",
        "core_ledger",
        "core_a2a",
        "core_mcp",
        "core_observability",
        "core_x402",
        "cryptography",
        "pydantic",
        "fastapi",
        "starlette",
        "httpx",
        "mcp",
        "psycopg",
        "psycopg2",
    }
    checked_files = 0

    for py_file in packages_dir.glob("*/src/**/*.py"):
        checked_files += 1
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in allowed_top_pkgs, f"{py_file} imports unexpected module {top}"
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                top = node.module.split(".")[0]
                assert top in allowed_top_pkgs, f"{py_file} imports unexpected module {top}"

    assert checked_files > 0


async def test_end_to_end_dual_protocol_auth_x402_and_ledger() -> None:
    issuer_keys = MLDSAKeyPair.generate()
    facilitator = InMemoryFacilitator(payer_address="buyer-local-wallet")
    ledger = SQLiteLedger(":memory:")
    price_micros = to_micros("0.05")
    daily_cap = to_micros("1.00")

    mcp = DualTransportMCPServer("paid-a2a-service")

    @mcp.tool()
    def ping_agent() -> dict[str, str | None]:
        auth = get_current_auth()
        return {"agent_id": auth.agent_id if auth else None}

    a2a = A2AServer(
        name="PaidService",
        description="Executes paid tasks guarded by AP2 mandates, trust badges, and x402.",
        url="http://testserver/a2a",
        auth_schemes=["bearer", "x402", "ap2-mandate"],
    )

    @a2a.skill(
        id="paid-lookup",
        name="Paid Lookup",
        description="Performs a paid lookup verified by ML-DSA-65 mandate + ledger reservation.",
        require_idempotency=True,
    )
    async def paid_lookup(envelope: TaskEnvelope, task: TaskRecord) -> dict[str, Any]:
        assert envelope.trust_attestation is not None
        att = verify_attestation(
            envelope.trust_attestation,
            issuer_keys,
            required_level="verified-spend-v1",
            expected_agent_id=envelope.caller_agent_id,
        )
        mandate_jwt = str(envelope.input["mandate_jwt"])
        mandate = verify_mandate(
            mandate_jwt,
            issuer_keys,
            expected_type=MandateType.PAYMENT,
            expected_agent_id=envelope.caller_agent_id,
        )
        reservation = ledger.reserve(
            agent_id=envelope.caller_agent_id,
            amount_micros=price_micros,
            currency="USDC",
            idempotency_key=str(envelope.idempotency_key),
            daily_hard_cap_micros=daily_cap,
            task_id=task.task_id,
            merchant="paid-service",
            mandate_hash=mandate.mandate_hash(),
        )
        _, tx, receipt = ledger.settle(
            reservation.id,
            protocol="x402",
            mandate_id=mandate.mandate_id,
            actual_amount_micros=price_micros,
        )
        return {
            "score": att.score,
            "transaction_id": tx.id,
            "receipt_hash": receipt.receipt_hash,
        }

    app = create_dual_protocol_app(
        title="PaidService",
        mcp_server=mcp,
        a2a_router=a2a.create_router(),
    )
    app.add_middleware(
        X402Middleware,
        routes=[
            X402RoutePrice(
                path="/a2a/tasks",
                method="POST",
                amount_micros=price_micros,
                pay_to="paid-service-wallet",
                asset="USDC",
                network="base-sepolia",
            )
        ],
        verifier=facilitator,
    )

    now = datetime.now(UTC)
    attestation_token = sign_attestation(
        TrustAttestationPayload(
            attestation_id="att-99",
            agent_id="buyer-agent-01",
            agent_card_hash=canonical_sha256({"name": "BuyerAgent"}),
            suite_id="safe-spend-agent-v1",
            level="verified-spend-v1",
            score=98.0,
            issued_at=now,
            expires_at=now + timedelta(days=7),
        ),
        issuer_keys,
    )
    signed_mandate = sign_mandate(
        AP2MandatePayload(
            mandate_id="mandate-99",
            mandate_type=MandateType.PAYMENT,
            agent_id="buyer-agent-01",
            max_amount_micros=price_micros,
            currency="USDC",
            merchant="paid-service",
            issued_at=now,
            expires_at=now + timedelta(minutes=10),
        ),
        issuer_keys,
    )

    async with (
        app.router.lifespan_context(app),
        X402Client(
            settler=facilitator,
            policy_hook=MaxAmountPolicyHook(max_amount_micros=to_micros("0.10")),
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client,
    ):
        x402_res = await client.post(
            "/a2a/tasks",
            json={
                "caller_agent_id": "buyer-agent-01",
                "skill_id": "paid-lookup",
                "idempotency_key": "e2e-task-1",
                "trust_attestation": attestation_token,
                "input": {"mandate_jwt": signed_mandate.jwt},
            },
        )
        assert x402_res.paid is True
        assert x402_res.response.status_code == 200
        body = x402_res.response.json()
        assert body["state"] == TaskState.COMPLETED.value
        assert body["output"]["score"] == 98.0

        settlement = decode_header_payload(
            x402_res.response.headers[HEADER_PAYMENT_RESPONSE],
            PaymentSettlementResult,
        )
        assert settlement.amount_micros == price_micros

        spend = ledger.get_daily_spend("buyer-agent-01", "USDC")
        assert spend.settled_micros == price_micros
        assert spend.pending_micros == 0

        mcp_res = await client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "X-Agent-Id": "buyer-agent-01",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ping_agent", "arguments": {}},
            },
        )
        assert mcp_res.paid is False
        assert mcp_res.response.status_code == 200
        mcp_data = mcp_res.response.json()["result"]
        assert mcp_data["structuredContent"] == {"agent_id": "buyer-agent-01"}

    ledger.close()


def test_unified_agent_suite_oss_exports() -> None:
    from agent_suite_oss import (
        __version__,
        core_a2a,
        core_ap2,
        core_auth,
        core_ledger,
        core_mcp,
        core_observability,
        core_x402,
    )

    assert __version__ == "0.3.0"
    assert hasattr(core_auth, "MLDSAKeyPair")
    assert hasattr(core_auth, "KeyRing")
    assert not hasattr(core_auth, "Ed25519KeyPair")
    assert hasattr(core_ap2, "sign_mandate")
    assert hasattr(core_ledger, "PostgresConnectionPool")
    assert hasattr(core_a2a, "A2AClient")
    assert hasattr(core_mcp, "DualTransportMCPServer")
    assert hasattr(core_observability, "ObservabilityMiddleware")
    assert hasattr(core_x402, "HTTPFacilitatorClient")
