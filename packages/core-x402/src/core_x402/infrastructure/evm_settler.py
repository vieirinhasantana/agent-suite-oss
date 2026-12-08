"""Reusable EVM network registry, ERC-20 ABI/EIP-3009 helpers, and x402 settler."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx

from core_x402.domain.exceptions import X402PaymentFailedError
from core_x402.domain.models import PaymentProof, PaymentRequirement

_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ERC20_TRANSFER_SELECTOR = "a9059cbb"
_DEFAULT_ERC20_GAS_LIMIT = 65_000


@dataclass(frozen=True, slots=True)
class EvmNetworkConfig:
    """Built-in EVM network & USDC token metadata."""

    chain_id: int
    usdc_contract: str
    token_name: str
    token_version: str
    explorer_tx_prefix: str


EVM_NETWORKS: dict[str, EvmNetworkConfig] = {
    "base-sepolia": EvmNetworkConfig(
        chain_id=84532,
        usdc_contract="0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        token_name="USDC",
        token_version="2",
        explorer_tx_prefix="https://sepolia.basescan.org/tx/",
    ),
    "base": EvmNetworkConfig(
        chain_id=8453,
        usdc_contract="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://basescan.org/tx/",
    ),
    "base-mainnet": EvmNetworkConfig(
        chain_id=8453,
        usdc_contract="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://basescan.org/tx/",
    ),
    "ethereum": EvmNetworkConfig(
        chain_id=1,
        usdc_contract="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://etherscan.io/tx/",
    ),
    "ethereum-mainnet": EvmNetworkConfig(
        chain_id=1,
        usdc_contract="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://etherscan.io/tx/",
    ),
    "sepolia": EvmNetworkConfig(
        chain_id=11155111,
        usdc_contract="0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
        token_name="USDC",
        token_version="2",
        explorer_tx_prefix="https://sepolia.etherscan.io/tx/",
    ),
    "ethereum-sepolia": EvmNetworkConfig(
        chain_id=11155111,
        usdc_contract="0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
        token_name="USDC",
        token_version="2",
        explorer_tx_prefix="https://sepolia.etherscan.io/tx/",
    ),
    "arbitrum-sepolia": EvmNetworkConfig(
        chain_id=421614,
        usdc_contract="0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d",
        token_name="USDC",
        token_version="2",
        explorer_tx_prefix="https://sepolia.arbiscan.io/tx/",
    ),
    "arbitrum": EvmNetworkConfig(
        chain_id=42161,
        usdc_contract="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://arbiscan.io/tx/",
    ),
    "arbitrum-one": EvmNetworkConfig(
        chain_id=42161,
        usdc_contract="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://arbiscan.io/tx/",
    ),
    "polygon": EvmNetworkConfig(
        chain_id=137,
        usdc_contract="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        token_name="USD Coin",
        token_version="2",
        explorer_tx_prefix="https://polygonscan.com/tx/",
    ),
}


@runtime_checkable
class EvmErc20TransferResult(Protocol):
    """Structural result returned by an ERC-20 transfer sender."""

    @property
    def tx_hash(self) -> str: ...

    @property
    def network(self) -> str: ...

    @property
    def asset(self) -> str: ...

    @property
    def from_address(self) -> str: ...

    @property
    def to_address(self) -> str: ...


@runtime_checkable
class EvmErc20Sender(Protocol):
    """Structural protocol for direct ERC-20 transaction broadcast fallback."""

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
    ) -> EvmErc20TransferResult: ...


def _load_eth_account() -> Any:
    try:
        return importlib.import_module("eth_account").Account
    except ImportError as exc:
        raise ImportError(
            "EVM crypto support requires 'eth-account'. "
            "Install it via `pip install 'agent-suite-oss[crypto]'` "
            "or `uv sync --extra crypto`."
        ) from exc


def is_valid_evm_address(address: str) -> bool:
    """Return True when address is a valid 20-byte 0x-prefixed hex EVM address."""
    return bool(_EVM_ADDR_RE.fullmatch(address.strip()))


def micros_to_token_base_units(amount_micros: int, decimals: int = 6) -> int:
    """Convert internal 1e-6 micros into integer ERC-20 base units without silent rounding."""
    if amount_micros <= 0:
        raise ValueError("Crypto transfer amount must be positive")
    if decimals < 0:
        raise ValueError("Token decimals must be non-negative")
    if decimals == 6:
        return amount_micros
    if decimals > 6:
        scale = int(10 ** (decimals - 6))
        return int(amount_micros * scale)
    divisor = int(10 ** (6 - decimals))
    if amount_micros % divisor != 0:
        raise ValueError(
            f"Amount {amount_micros} micros cannot be represented with {decimals} decimals"
        )
    return int(amount_micros // divisor)


def encode_erc20_transfer_data(to_address: str, amount_base_units: int) -> str:
    """Encode ABI calldata for ERC-20 `transfer(address,uint256)`."""
    addr = to_address.strip()
    if not is_valid_evm_address(addr):
        raise ValueError(f"Invalid EVM recipient address: {to_address!r}")
    if amount_base_units <= 0:
        raise ValueError("ERC-20 transfer amount must be positive")
    addr_word = addr[2:].lower().rjust(64, "0")
    amount_word = f"{amount_base_units:064x}"
    return f"0x{_ERC20_TRANSFER_SELECTOR}{addr_word}{amount_word}"


def resolve_evm_network_config(
    network: str,
    *,
    token_contract_override: str | None = None,
    chain_id_override: int | None = None,
) -> tuple[int, str, str, str, str | None]:
    """Resolve chain ID, USDC contract, EIP-712 domain metadata, and explorer URL prefix."""
    known = EVM_NETWORKS.get(network.strip().lower())
    if known is not None:
        chain_id = chain_id_override or known.chain_id
        contract = token_contract_override or known.usdc_contract
        token_name = known.token_name
        token_version = known.token_version
        explorer_prefix: str | None = known.explorer_tx_prefix
    else:
        if chain_id_override is None or not token_contract_override:
            raise ValueError(
                f"Unsupported EVM network {network!r}; provide custom chain_id and token_contract"
            )
        chain_id = chain_id_override
        contract = token_contract_override
        token_name = "USDC"
        token_version = "2"
        explorer_prefix = None

    if not is_valid_evm_address(contract):
        raise ValueError(f"Invalid EVM token_contract address: {contract!r}")
    return chain_id, contract, token_name, token_version, explorer_prefix


def sign_eip3009_authorization(
    *,
    private_key: str,
    to_address: str,
    amount_base_units: int,
    chain_id: int,
    token_contract: str,
    token_name: str,
    token_version: str,
    nonce_seed: str,
    validity_seconds: int = 300,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Sign an EIP-712 / EIP-3009 `TransferWithAuthorization` payload for USDC."""
    if not is_valid_evm_address(to_address):
        raise ValueError(f"Invalid EVM recipient address: {to_address!r}")
    if not is_valid_evm_address(token_contract):
        raise ValueError(f"Invalid EVM token_contract address: {token_contract!r}")
    if amount_base_units <= 0:
        raise ValueError("EIP-3009 amount_base_units must be positive")

    account_cls = _load_eth_account()
    signer = account_cls.from_key(private_key.strip())
    ts = int(time.time()) if now_ts is None else now_ts
    valid_after = max(0, ts - 30)
    valid_before = ts + max(30, validity_seconds)
    nonce_bytes = hashlib.sha256(nonce_seed.encode("utf-8")).digest()
    nonce_hex = f"0x{nonce_bytes.hex()}"

    domain_data = {
        "name": token_name,
        "version": token_version,
        "chainId": chain_id,
        "verifyingContract": token_contract,
    }
    message_types = {
        "TransferWithAuthorization": [
            {"name": "from", "type": "address"},
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "validAfter", "type": "uint256"},
            {"name": "validBefore", "type": "uint256"},
            {"name": "nonce", "type": "bytes32"},
        ]
    }
    message_data = {
        "from": signer.address,
        "to": to_address.strip(),
        "value": amount_base_units,
        "validAfter": valid_after,
        "validBefore": valid_before,
        "nonce": nonce_bytes,
    }
    signed = account_cls.sign_typed_data(
        private_key.strip(),
        domain_data=domain_data,
        message_types=message_types,
        message_data=message_data,
    )
    signature_hex = f"0x{bytes(signed.signature).hex()}"
    return {
        "from": signer.address,
        "to": to_address.strip(),
        "value": str(amount_base_units),
        "validAfter": valid_after,
        "validBefore": valid_before,
        "nonce": nonce_hex,
        "signature": signature_hex,
        "chainId": chain_id,
        "verifyingContract": token_contract,
    }


def _validate_http_url(url: str, *, label: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported {label}: {url!r}")
    return url.rstrip("/")


def _parse_int_hex(value: Any, *, field_name: str, network: str) -> int:
    try:
        if isinstance(value, int):
            return value
        return int(str(value), 0)
    except (TypeError, ValueError) as exc:
        raise X402PaymentFailedError(
            f"Invalid RPC integer for {field_name} on {network}: {value!r}"
        ) from exc


@dataclass(frozen=True, slots=True)
class _RpcTransferResult:
    tx_hash: str
    network: str
    asset: str
    from_address: str
    to_address: str


class _RpcErc20Sender:
    """Minimal standalone EIP-1559 ERC-20 sender over JSON-RPC for EvmX402Settler."""

    def __init__(
        self,
        *,
        rpc_url: str,
        private_key: str,
        default_token_contract: str | None = None,
        default_chain_id: int | None = None,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        resolved_rpc = _validate_http_url(rpc_url, label="EVM rpc_url")
        account_cls = _load_eth_account()
        signer = account_cls.from_key(private_key.strip())
        self._account_cls = account_cls
        self._private_key = private_key.strip()
        self.signer_address: str = str(signer.address)
        self._default_token_contract = default_token_contract
        self._default_chain_id = default_chain_id
        self._tx_lock = asyncio.Lock()
        self._rpc_id = 0
        self._client = httpx.AsyncClient(
            base_url=resolved_rpc,
            timeout=timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _rpc_call(self, method: str, params: list[Any], *, network: str) -> Any:
        self._rpc_id += 1
        req_payload = {"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": params}
        try:
            resp = await self._client.post("", json=req_payload)
        except httpx.HTTPError as exc:
            raise X402PaymentFailedError(
                f"EVM JSON-RPC transport failure ({method} on {network}): {exc}"
            ) from exc

        if resp.status_code >= 400:
            raise X402PaymentFailedError(
                f"EVM JSON-RPC HTTP {resp.status_code} during {method} on {network}"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise X402PaymentFailedError(
                f"EVM JSON-RPC returned invalid JSON for {method} on {network}"
            ) from exc

        if not isinstance(payload, dict):
            raise X402PaymentFailedError(
                f"Unexpected JSON-RPC response payload for {method} on {network}"
            )
        err = payload.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or f"RPC error in {method}")
            raise X402PaymentFailedError(f"EVM JSON-RPC error on {network}: {msg}")
        return payload.get("result")

    async def _fetch_fee_params(self, *, network: str) -> tuple[int, int]:
        raw_gas_price = await self._rpc_call("eth_gasPrice", [], network=network)
        base_fee = max(1, _parse_int_hex(raw_gas_price, field_name="eth_gasPrice", network=network))
        priority_fee = min(base_fee, 1_000_000_000)
        try:
            raw_prio = await self._rpc_call("eth_maxPriorityFeePerGas", [], network=network)
            if raw_prio is not None:
                parsed = _parse_int_hex(
                    raw_prio, field_name="eth_maxPriorityFeePerGas", network=network
                )
                priority_fee = max(0, parsed)
        except X402PaymentFailedError:
            pass
        return max(base_fee * 2 + priority_fee, priority_fee), priority_fee

    async def _estimate_gas_limit(
        self, *, token_contract: str, calldata: str, network: str
    ) -> int:
        try:
            raw_est = await self._rpc_call(
                "eth_estimateGas",
                [{"from": self.signer_address, "to": token_contract, "data": calldata}],
                network=network,
            )
            est = _parse_int_hex(raw_est, field_name="eth_estimateGas", network=network)
            return max(_DEFAULT_ERC20_GAS_LIMIT, int(est * 1.2))
        except X402PaymentFailedError:
            return _DEFAULT_ERC20_GAS_LIMIT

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
    ) -> _RpcTransferResult:
        del idempotency_key, wait_for_receipt
        resolved_asset = asset.upper()
        if (
            resolved_asset != "USDC"
            and token_contract is None
            and self._default_token_contract is None
        ):
            raise X402PaymentFailedError(
                f"Asset {resolved_asset!r} requires an explicit token_contract address"
            )
        chain_id, contract, _, _, _ = resolve_evm_network_config(
            network,
            token_contract_override=token_contract or self._default_token_contract,
            chain_id_override=self._default_chain_id,
        )
        calldata = encode_erc20_transfer_data(to_address, amount_base_units)

        async with self._tx_lock:
            raw_nonce = await self._rpc_call(
                "eth_getTransactionCount",
                [self.signer_address, "pending"],
                network=network,
            )
            nonce = _parse_int_hex(
                raw_nonce, field_name="eth_getTransactionCount", network=network
            )
            max_fee, priority_fee = await self._fetch_fee_params(network=network)
            gas_limit = await self._estimate_gas_limit(
                token_contract=contract, calldata=calldata, network=network
            )
            tx_dict: dict[str, Any] = {
                "type": 2,
                "chainId": chain_id,
                "nonce": nonce,
                "to": contract,
                "value": 0,
                "data": calldata,
                "gas": gas_limit,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": priority_fee,
            }
            signed = self._account_cls.sign_transaction(tx_dict, self._private_key)
            raw_tx_hex = f"0x{bytes(signed.raw_transaction).hex()}"
            broadcast_res = await self._rpc_call(
                "eth_sendRawTransaction", [raw_tx_hex], network=network
            )
            tx_hash = str(broadcast_res or f"0x{bytes(signed.hash).hex()}")

        return _RpcTransferResult(
            tx_hash=tx_hash,
            network=network,
            asset=resolved_asset,
            from_address=self.signer_address,
            to_address=to_address.strip(),
        )


class EvmX402Settler:
    """Real EVM PaymentSettler using EIP-3009 facilitator settlement or direct ERC-20 RPC."""

    def __init__(
        self,
        *,
        private_key: str,
        facilitator_url: str | None = None,
        facilitator_api_key: str | None = None,
        erc20_sender: EvmErc20Sender | None = None,
        rpc_url: str | None = None,
        token_contract: str | None = None,
        chain_id: int | None = None,
        validity_seconds: int = 300,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not private_key or not private_key.strip():
            raise ValueError("EvmX402Settler private_key must be non-empty")
        account_cls = _load_eth_account()
        signer = account_cls.from_key(private_key.strip())

        self._private_key = private_key.strip()
        self.payer_address: str = str(signer.address)
        self._facilitator_url = (
            _validate_http_url(facilitator_url, label="x402 facilitator_url")
            if facilitator_url
            else None
        )
        self._facilitator_api_key = facilitator_api_key
        self._token_contract = token_contract
        self._chain_id = chain_id
        self._validity_seconds = validity_seconds
        self._sender: EvmErc20Sender | None = erc20_sender
        self._owns_sender = False
        self._owned_rpc_sender: _RpcErc20Sender | None = None
        if self._sender is None and rpc_url:
            rpc_sender = _RpcErc20Sender(
                rpc_url=rpc_url,
                private_key=self._private_key,
                default_token_contract=token_contract,
                default_chain_id=chain_id,
                transport=transport,
            )
            self._sender = rpc_sender
            self._owned_rpc_sender = rpc_sender
            self._owns_sender = True
        if self._facilitator_url is None and self._sender is None:
            raise ValueError("EvmX402Settler requires facilitator_url, erc20_sender, or rpc_url")

        self._client = (
            httpx.AsyncClient(
                base_url=self._facilitator_url,
                timeout=timeout_seconds,
                transport=transport,
            )
            if self._facilitator_url
            else None
        )

    async def aclose(self) -> None:
        """Close owned HTTP facilitator and RPC sender clients."""
        if self._client is not None:
            await self._client.aclose()
        if self._owns_sender and self._owned_rpc_sender is not None:
            await self._owned_rpc_sender.aclose()

    async def _settle_via_facilitator(
        self,
        client: httpx.AsyncClient,
        requirement: PaymentRequirement,
        amount_base_units: int,
    ) -> PaymentProof:
        chain_id, contract, token_name, token_version, _ = resolve_evm_network_config(
            requirement.network,
            token_contract_override=self._token_contract,
            chain_id_override=self._chain_id,
        )
        authorization = sign_eip3009_authorization(
            private_key=self._private_key,
            to_address=requirement.pay_to,
            amount_base_units=amount_base_units,
            chain_id=chain_id,
            token_contract=contract,
            token_name=token_name,
            token_version=token_version,
            nonce_seed=f"{requirement.network}:{requirement.resource}:{requirement.nonce}",
            validity_seconds=self._validity_seconds,
        )
        headers = (
            {"Authorization": f"Bearer {self._facilitator_api_key}"}
            if self._facilitator_api_key
            else {}
        )
        try:
            resp = await client.post(
                "/settle",
                json={
                    "requirement": requirement.model_dump(mode="json"),
                    "authorization": authorization,
                },
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise X402PaymentFailedError(f"x402 facilitator /settle failed: {exc}") from exc
        if resp.status_code >= 400:
            raise X402PaymentFailedError(
                f"x402 facilitator /settle returned HTTP {resp.status_code}: {resp.text}"
            )
        data = resp.json()
        tx_hash = str(data.get("tx_hash") or data.get("transaction") or "")
        if not tx_hash:
            raise X402PaymentFailedError("x402 facilitator /settle missing tx_hash")
        return PaymentProof(
            scheme=requirement.scheme,
            network=requirement.network,
            asset=requirement.asset,
            amount_micros=requirement.amount_micros,
            pay_to=requirement.pay_to,
            payer=str(data.get("payer") or self.payer_address),
            tx_hash=tx_hash,
            nonce=requirement.nonce,
        )

    async def settle(self, requirement: PaymentRequirement) -> PaymentProof:
        """Sign an EIP-3009 USDC authorization or broadcast direct ERC-20 transfer for x402."""
        if not is_valid_evm_address(requirement.pay_to):
            raise X402PaymentFailedError(
                f"Invalid EVM pay_to address in x402 challenge: {requirement.pay_to!r}"
            )
        amount_base_units = micros_to_token_base_units(requirement.amount_micros, decimals=6)

        if self._client is not None:
            return await self._settle_via_facilitator(
                self._client, requirement, amount_base_units
            )

        assert self._sender is not None
        try:
            transfer = await self._sender.transfer_erc20(
                to_address=requirement.pay_to,
                amount_base_units=amount_base_units,
                asset=requirement.asset,
                network=requirement.network,
                idempotency_key=f"x402:{requirement.nonce}",
                token_contract=self._token_contract,
            )
        except X402PaymentFailedError:
            raise
        except Exception as exc:
            raise X402PaymentFailedError(f"EVM ERC-20 settlement failed: {exc}") from exc

        return PaymentProof(
            scheme=requirement.scheme,
            network=transfer.network,
            asset=transfer.asset,
            amount_micros=requirement.amount_micros,
            pay_to=transfer.to_address,
            payer=transfer.from_address,
            tx_hash=transfer.tx_hash,
            nonce=requirement.nonce,
        )
