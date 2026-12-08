"""Unit and ASGI integration tests for EvmX402Settler and EVM/EIP-3009 helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import pytest
from core_x402 import (
    HEADER_PAYMENT_RESPONSE,
    EvmX402Settler,
    MaxAmountPolicyHook,
    PaymentProof,
    PaymentRequirement,
    PaymentSettlementResult,
    X402Client,
    X402Middleware,
    X402PaymentFailedError,
    X402RoutePrice,
    decode_header_payload,
    encode_erc20_transfer_data,
    is_valid_evm_address,
    micros_to_token_base_units,
    resolve_evm_network_config,
    sign_eip3009_authorization,
)
from eth_account import Account
from eth_account.messages import encode_typed_data
from fastapi import FastAPI

# Publicly known Hardhat/Anvil test key #0 (zero real funds; tests secp256k1 signing)
_DUMMY_TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
_DUMMY_SIGNER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
_RECIPIENT = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
_BASE_SEPOLIA_USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"


def test_evm_helpers_and_eip3009_signature_recovery() -> None:
    assert is_valid_evm_address(_RECIPIENT) is True
    assert is_valid_evm_address("not-an-address") is False

    assert micros_to_token_base_units(12_500_000, decimals=6) == 12_500_000
    assert micros_to_token_base_units(2_000_000, decimals=8) == 200_000_000
    with pytest.raises(ValueError, match="positive"):
        micros_to_token_base_units(0, decimals=6)

    chain_id, contract, name, version, explorer = resolve_evm_network_config("base-sepolia")
    assert chain_id == 84532
    assert contract == _BASE_SEPOLIA_USDC
    assert name == "USDC"
    assert version == "2"
    assert explorer == "https://sepolia.basescan.org/tx/"

    calldata = encode_erc20_transfer_data(_RECIPIENT, 12_500_000)
    assert calldata.startswith("0xa9059cbb")
    assert len(calldata) == 2 + 8 + 64 + 64
    assert calldata[10:74].endswith(_RECIPIENT[2:].lower())
    assert int(calldata[74:], 16) == 12_500_000

    with pytest.raises(ValueError, match="Invalid EVM recipient"):
        encode_erc20_transfer_data("not-an-address", 100)

    auth = sign_eip3009_authorization(
        private_key=_DUMMY_TEST_KEY,
        to_address=_RECIPIENT,
        amount_base_units=5_000_000,
        chain_id=84532,
        token_contract=_BASE_SEPOLIA_USDC,
        token_name="USDC",
        token_version="2",
        nonce_seed="nonce-3009-1",
        validity_seconds=300,
        now_ts=1_700_000_000,
    )
    assert auth["from"] == _DUMMY_SIGNER
    assert auth["to"] == _RECIPIENT
    assert auth["value"] == "5000000"

    signable = encode_typed_data(
        domain_data={
            "name": "USDC",
            "version": "2",
            "chainId": 84532,
            "verifyingContract": _BASE_SEPOLIA_USDC,
        },
        message_types={
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"},
                {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"},
                {"name": "nonce", "type": "bytes32"},
            ]
        },
        message_data={
            "from": auth["from"],
            "to": auth["to"],
            "value": int(auth["value"]),
            "validAfter": auth["validAfter"],
            "validBefore": auth["validBefore"],
            "nonce": bytes.fromhex(auth["nonce"][2:]),
        },
    )
    recovered = Account.recover_message(signable, signature=bytes.fromhex(auth["signature"][2:]))
    assert recovered == _DUMMY_SIGNER


async def test_evm_x402_settler_facilitator_rpc_and_injected_sender_modes() -> None:
    req = PaymentRequirement(
        network="base-sepolia",
        asset="USDC",
        amount_micros=3_500_000,
        pay_to=_RECIPIENT,
        resource="/report",
        nonce="n-x402-1",
    )

    # 1. Facilitator mode (EIP-3009 signed authorization)
    def fac_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert request.headers["Authorization"] == "Bearer fac-key"
        assert body["authorization"]["from"] == _DUMMY_SIGNER
        assert body["authorization"]["value"] == "3500000"
        return httpx.Response(200, json={"tx_hash": f"0x{'cd' * 32}"})

    settler_fac = EvmX402Settler(
        private_key=_DUMMY_TEST_KEY,
        facilitator_url="https://x402.facilitator.example",
        facilitator_api_key="fac-key",
        transport=httpx.MockTransport(fac_handler),
    )
    try:
        proof = await settler_fac.settle(req)
        assert proof.tx_hash == f"0x{'cd' * 32}"
        assert proof.payer == _DUMMY_SIGNER

        with pytest.raises(X402PaymentFailedError, match="Invalid EVM pay_to"):
            await settler_fac.settle(req.model_copy(update={"pay_to": "not-hex"}))
    finally:
        await settler_fac.aclose()

    # 2. Standalone JSON-RPC mode + Account.recover_transaction signature verification
    sent_raw_txs: list[str] = []

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        m = body["method"]
        if m == "eth_getTransactionCount":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x2"})
        if m in {"eth_gasPrice", "eth_maxPriorityFeePerGas", "eth_estimateGas"}:
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x10000"}
            )
        if m == "eth_sendRawTransaction":
            sent_raw_txs.append(str(body["params"][0]))
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": f"0x{'ef' * 32}"}
            )
        return httpx.Response(404, json={"error": {"message": "unknown"}})

    settler_rpc = EvmX402Settler(
        private_key=_DUMMY_TEST_KEY,
        rpc_url="https://sepolia.base.org",
        transport=httpx.MockTransport(rpc_handler),
    )
    try:
        proof_rpc = await settler_rpc.settle(req)
        assert proof_rpc.tx_hash == f"0x{'ef' * 32}"
        assert proof_rpc.payer == _DUMMY_SIGNER
        assert Account.recover_transaction(sent_raw_txs[0]) == _DUMMY_SIGNER
    finally:
        await settler_rpc.aclose()

    # 3. RPC error maps to X402PaymentFailedError
    def rpc_err_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "error": {"code": -32000, "message": "insufficient funds"},
            },
        )

    settler_err = EvmX402Settler(
        private_key=_DUMMY_TEST_KEY,
        rpc_url="https://sepolia.base.org",
        transport=httpx.MockTransport(rpc_err_handler),
    )
    try:
        with pytest.raises(X402PaymentFailedError, match="insufficient funds"):
            await settler_err.settle(req)
    finally:
        await settler_err.aclose()

    # 4. Injected custom EvmErc20Sender mode
    @dataclass(frozen=True)
    class _FakeTransferResult:
        tx_hash: str
        network: str
        asset: str
        from_address: str
        to_address: str

    class _FakeSender:
        async def transfer_erc20(
            self,
            *,
            to_address: str,
            amount_base_units: int,
            asset: str,
            network: str,
            idempotency_key: str,
            token_contract: str | None = None,
            wait_for_receipt: bool = False,
        ) -> _FakeTransferResult:
            del token_contract, wait_for_receipt
            assert idempotency_key == "x402:n-x402-1"
            assert amount_base_units == 3_500_000
            return _FakeTransferResult(
                tx_hash=f"0x{'99' * 32}",
                network=network,
                asset=asset,
                from_address=_DUMMY_SIGNER,
                to_address=to_address,
            )

    settler_custom = EvmX402Settler(
        private_key=_DUMMY_TEST_KEY,
        erc20_sender=_FakeSender(),
    )
    try:
        proof_custom = await settler_custom.settle(req)
        assert proof_custom.tx_hash == f"0x{'99' * 32}"
        assert proof_custom.payer == _DUMMY_SIGNER
    finally:
        await settler_custom.aclose()


async def test_x402_client_with_evm_x402_settler_end_to_end() -> None:
    verified_authorizations: list[dict[str, object]] = []

    class _MockFacilitatorApp:
        def handle(self, request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            auth = payload["authorization"]
            signable = encode_typed_data(
                domain_data={
                    "name": "USDC",
                    "version": "2",
                    "chainId": auth["chainId"],
                    "verifyingContract": auth["verifyingContract"],
                },
                message_types={
                    "TransferWithAuthorization": [
                        {"name": "from", "type": "address"},
                        {"name": "to", "type": "address"},
                        {"name": "value", "type": "uint256"},
                        {"name": "validAfter", "type": "uint256"},
                        {"name": "validBefore", "type": "uint256"},
                        {"name": "nonce", "type": "bytes32"},
                    ]
                },
                message_data={
                    "from": auth["from"],
                    "to": auth["to"],
                    "value": int(auth["value"]),
                    "validAfter": auth["validAfter"],
                    "validBefore": auth["validBefore"],
                    "nonce": bytes.fromhex(auth["nonce"][2:]),
                },
            )
            recovered = Account.recover_message(
                signable, signature=bytes.fromhex(auth["signature"][2:])
            )
            assert recovered == _DUMMY_SIGNER
            verified_authorizations.append(auth)
            return httpx.Response(200, json={"tx_hash": f"0x{'77' * 32}"})

    class _MockVerifier:
        async def verify(
            self, proof: PaymentProof, requirement: PaymentRequirement
        ) -> PaymentSettlementResult | None:
            if proof.tx_hash == f"0x{'77' * 32}" and proof.payer == _DUMMY_SIGNER:
                return PaymentSettlementResult(
                    settled=True,
                    tx_hash=proof.tx_hash,
                    network=requirement.network,
                    asset=requirement.asset,
                    amount_micros=proof.amount_micros,
                    payer=proof.payer,
                    settled_at=datetime.now(UTC),
                )
            return None

    merchant_api = FastAPI()
    merchant_api.add_middleware(
        X402Middleware,
        routes=[
            X402RoutePrice(
                path="/paid-data",
                method="GET",
                amount_micros=8_000_000,
                pay_to=_RECIPIENT,
                asset="USDC",
                network="base-sepolia",
            )
        ],
        verifier=_MockVerifier(),
    )

    @merchant_api.get("/paid-data")
    async def paid_data() -> dict[str, str]:
        return {"secret": "onchain-verified"}

    facilitator_mock = _MockFacilitatorApp()
    merchant_transport = httpx.ASGITransport(app=merchant_api)

    class _RoutedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if "facilitator.example" in str(request.url):
                return facilitator_mock.handle(request)
            return await merchant_transport.handle_async_request(request)

    routed = _RoutedTransport()
    settler = EvmX402Settler(
        private_key=_DUMMY_TEST_KEY,
        facilitator_url="https://facilitator.example",
        transport=routed,
    )
    try:
        async with X402Client(
            settler=settler,
            policy_hook=MaxAmountPolicyHook(max_amount_micros=10_000_000),
            transport=routed,
            base_url="https://merchant.example",
        ) as client:
            res = await client.get("/paid-data")
            assert res.paid is True
            assert res.response.status_code == 200
            assert res.response.json() == {"secret": "onchain-verified"}
            settlement = decode_header_payload(
                res.response.headers[HEADER_PAYMENT_RESPONSE],
                PaymentSettlementResult,
            )
            assert settlement.tx_hash == f"0x{'77' * 32}"
            assert len(verified_authorizations) == 1
    finally:
        await settler.aclose()
