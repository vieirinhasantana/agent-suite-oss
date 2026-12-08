<p align="center">
  <img src="https://raw.githubusercontent.com/vieirinhasantana/agent-suite-oss/main/assets/logo.jpg" alt="agent-suite-oss logo" width="240" />
</p>

# agent-suite-oss

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-111111.svg)](https://www.python.org/downloads/)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-111111.svg)](LICENSE)
[![Website](https://img.shields.io/badge/website-agent--suite.dev-111111.svg)](https://agent-suite.dev)
[![CI](https://github.com/vieirinhasantana/agent-suite-oss/actions/workflows/ci.yml/badge.svg)](https://github.com/vieirinhasantana/agent-suite-oss/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agent-suite-oss?label=PyPI&cacheSeconds=300)](https://pypi.org/project/agent-suite-oss/)
[![PyPI - Python](https://img.shields.io/pypi/pyversions/agent-suite-oss?cacheSeconds=300)](https://pypi.org/project/agent-suite-oss/)
[![GitHub release](https://img.shields.io/github/v/release/vieirinhasantana/agent-suite-oss?cacheSeconds=300)](https://github.com/vieirinhasantana/agent-suite-oss/releases)

Open-core Python 3.12+ foundation for building **dual-protocol AI agent services** with **MCP** (`stdio` + Streamable HTTP), **A2A** (`Agent Card` + task lifecycle), **AP2 mandates**, **post-quantum ML-DSA-65 (FIPS 204) cryptography**, a **decimal-safe SQLite & PostgreSQL sub-ledger**, and **HTTP 402 (`x402`) payments**.

Website: https://agent-suite.dev · Repository: https://github.com/vieirinhasantana/agent-suite-oss

---

## Key Features

- **Dual-Protocol by Default (`core_mcp` + `core_a2a`):** Serve Model Context Protocol (`stdio` and Streamable HTTP on `/mcp`) alongside Agent-to-Agent (`GET /.well-known/agent-card.json` and `/a2a/tasks` with UUID v7, `input-required`, cancellation, and webhooks) in one FastAPI app.
- **Post-Quantum Auth (`core_auth`):** Generate/load NIST FIPS 204 ML-DSA-65 keypairs (`MLDSAKeyPair`, PEM & AKP JWK), sign/verify strict `ML-DSA-65` compact JWTs, and validate verifiable trust attestations with revocation support.
- **AP2 Mandate Chaining (`core_ap2`):** Create, chain, sign, and verify `Intent -> Cart -> Payment` mandates while enforcing currency consistency, expiration bounds, and parent cap limits.
- **Atomic Micro-Unit Ledger (`core_ledger`):** Store amounts as integer micro-units (`1e-6`, rejecting `float` inputs), prevent concurrent overspend via SQLite `BEGIN IMMEDIATE` reservations, enforce idempotency, emit deterministic receipts, and export CSVs.
- **HTTP 402 Payments (`core_x402`):** Pure ASGI `X402Middleware` and `X402Client` (`httpx`) with pre-payment policy hooks and replay protection.
- **Strictly Typed & Zero Coupling:** Ships PEP 561 `py.typed` markers across all modules with zero downstream product dependencies.

---

## Installation

```bash
pip install agent-suite-oss
# With optional EVM / EIP-3009 x402 settlement support:
pip install 'agent-suite-oss[crypto]'
```

Or with [`uv`](https://docs.astral.sh/uv/):

```bash
uv add agent-suite-oss
```

---

## Included Modules

| Module | Purpose |
| :--- | :--- |
| `core_mcp` | `DualTransportMCPServer` (`stdio` + Streamable HTTP), OAuth 2.1 RFC 9728 metadata, `TokenVerifier` (`MLDSAJWTVerifier` / `OAuth2IntrospectionVerifier`), scoped tools, `create_dual_protocol_app` |
| `core_a2a` | `A2AServer`, `A2AClient`, RFC 9562 `uuid7`, `AgentCard`, async tasks + SSE streaming, Bearer auth, memory/SQLite/PostgreSQL & native async `AsyncPostgresTaskStore`, signed anti-DNS-rebinding `WebhookDispatcher` |
| `core_auth` | `MLDSAKeyPair`, `KeyRing` / `/.well-known/jwks.json`, `sign_jwt` / `verify_jwt` (`ML-DSA-65`, `aud`/`jti`), persistent `RevocationStore`, `TrustAttestationPayload` |
| `core_ap2` | `AP2MandatePayload`, `sign_mandate` / `verify_mandate` (key rotation + revocation), `create_intent_mandate` -> `create_cart_mandate` -> `create_payment_mandate` |
| `core_ledger` | `SQLiteLedger`, `PostgresLedger` + `PostgresConnectionPool` & native async `AsyncPostgresLedger` (`[async-postgres]`), schema migrations, `to_micros` / `from_micros`, atomic `reserve` / `settle` / `release` / `expire_stale_reservations`, CSV export |
| `core_x402` | `X402Middleware` (path templates & strict nonce), `X402Client`, `HTTPFacilitatorClient`, `EvmX402Settler` (`sign_eip3009_authorization` & EVM helpers via `[crypto]`), persistent `X402ReplayStore`, `MaxAmountPolicyHook`, `InMemoryFacilitator` |
| `core_observability` | `ObservabilityMiddleware`, W3C `traceparent` + `x-correlation-id` propagation, `JsonLogFormatter`, zero-hard-dep OpenTelemetry `start_span` |

---

## Quickstart

### 1. Dual-Protocol Server (MCP + A2A)

```python
from agent_suite_oss import core_a2a, core_mcp

mcp = core_mcp.DualTransportMCPServer("my-agent-service")


@mcp.tool()
def ping_agent(note: str = "ok") -> dict[str, str | None]:
    auth = core_mcp.get_current_auth()
    return {"note": note, "agent_id": auth.agent_id if auth else None}


a2a = core_a2a.A2AServer(
    name="MyAgentService",
    description="Dual-protocol MCP and A2A agent service.",
    url="https://api.example.com/a2a",
    auth_schemes=["bearer", "x402", "ap2-mandate"],
)


@a2a.skill(
    id="echo",
    name="Echo",
    description="Echoes caller input.",
    require_idempotency=True,
)
async def echo_skill(
    envelope: core_a2a.TaskEnvelope, task: core_a2a.TaskRecord
) -> dict[str, object]:
    return {"task_id": task.task_id, "echo": envelope.input}


app = core_mcp.create_dual_protocol_app(
    title="MyAgentService",
    mcp_server=mcp,
    a2a_router=a2a.create_router(),
)
```

- `GET /health` -> service health status
- `POST /mcp` -> MCP Streamable HTTP endpoint (or call `mcp.run_stdio()` for local `stdio`)
- `GET /.well-known/agent-card.json` -> A2A Agent Card
- `POST /a2a/tasks`, `GET /a2a/tasks/{task_id}`, `POST /a2a/tasks/{task_id}/input`, `POST /a2a/tasks/{task_id}/cancel`

---

### 2. AP2 Mandate Chaining (`Intent -> Cart -> Payment`)

```python
from datetime import UTC, datetime, timedelta

from agent_suite_oss import core_ap2, core_auth, core_ledger

keys = core_auth.MLDSAKeyPair.generate()
expires = datetime.now(UTC) + timedelta(minutes=30)

intent = core_ap2.create_intent_mandate(
    agent_id="research-agent-01",
    max_amount_micros=core_ledger.to_micros("100.00"),
    currency="USD",
    allowed_domains=["api.vendor.example"],
    expires_at=expires,
)
cart = core_ap2.create_cart_mandate(
    intent,
    max_amount_micros=core_ledger.to_micros("25.00"),
    merchant="vendor-api",
)
payment = core_ap2.create_payment_mandate(
    cart,
    max_amount_micros=core_ledger.to_micros("25.00"),
)

signed = core_ap2.sign_mandate(payment, keys)
verified = core_ap2.verify_mandate(
    signed.jwt,
    keys,
    expected_type=core_ap2.MandateType.PAYMENT,
    expected_agent_id="research-agent-01",
    expected_parent_hash=cart.mandate_hash(),
)
```

---

### 3. Atomic SQLite Sub-Ledger (`1e-6` Precision)

```python
from agent_suite_oss import core_ledger

with core_ledger.SQLiteLedger("./ledger.db") as ledger:
    reservation = ledger.reserve(
        agent_id="research-agent-01",
        amount_micros=core_ledger.to_micros("5.00"),
        currency="USD",
        idempotency_key="order-123",
        daily_hard_cap_micros=core_ledger.to_micros("50.00"),
        merchant="api.vendor.example",
    )
    _, tx, receipt = ledger.settle(
        reservation.id,
        protocol="x402",
        actual_amount_micros=core_ledger.to_micros("4.50"),
    )
    print(receipt.receipt_hash, core_ledger.format_micros(tx.amount_micros, tx.currency))
```

---

### 4. HTTP 402 (`x402`) Middleware & Client

```python
from fastapi import FastAPI

from agent_suite_oss import core_ledger, core_x402

facilitator = core_x402.InMemoryFacilitator(payer_address="buyer-wallet")
app = FastAPI()
app.add_middleware(
    core_x402.X402Middleware,
    routes=[
        core_x402.X402RoutePrice(
            path="/paid/search",
            method="POST",
            amount_micros=core_ledger.to_micros("0.05"),
            pay_to="merchant-wallet",
            asset="USDC",
            network="base-sepolia",
        )
    ],
    verifier=facilitator,
)
```

On the client side, `core_x402.X402Client` intercepts `402 Payment Required`, runs your `PaymentPolicyHook` (e.g., `MaxAmountPolicyHook`), settles via `PaymentSettler` (including `EvmX402Settler` with `agent-suite-oss[crypto]` for real EIP-3009 USDC authorizations or direct ERC-20 RPC), and retries once with `X-PAYMENT`.

---

## Security Highlights

- **Out-of-Band MCP Auth:** `DualTransportMCPServer.tool` inspects tool signatures and rejects credential parameter names (`api_key`, `bearer_token`, `authorization`, `access_token`, `secret_key`, `auth_token`) so secrets are resolved only from HTTP headers or environment variables.
- **Strict JWT Verification:** `verify_jwt` enforces `alg == "ML-DSA-65"` before decoding, preventing classical and algorithm-confusion attacks.
- **Webhook SSRF Guard:** `WebhookDispatcher` enforces `http`/`https` schemes and blocks `localhost`, loopback, link-local (`169.254.169.254`), and private IP literals by default.
- **Float Rejection:** `core_ledger.to_micros` rejects `float` and `bool` values at runtime to eliminate binary floating-point drift.

---

## Development & Publishing

```bash
uv sync
uv run ruff check src packages tests
uv run pytest -v
uv build
```

Releases are published to PyPI via GitHub Actions Trusted Publishing (`.github/workflows/publish.yml`).

---

## License

Licensed under the [Apache License 2.0](LICENSE).
