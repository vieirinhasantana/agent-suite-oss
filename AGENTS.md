# AGENTS.md — `agent-suite-oss` Guide for Coding Agents

This file tells LLMs and engineers **what lives where**, **what dependencies are legal**, and **where to add new code** without violating Clean Architecture, PEP 8, or zero-product-coupling guarantees.

## 1. Repository Purpose
`agent-suite-oss` is the Open Core Python platform published to PyPI as `agent-suite-oss`. It provides 6 protocol and security building blocks consumed by `perkfold`, `huntline`, and `classloom` (never the reverse):

| Package | Path | Responsibility |
| :--- | :--- | :--- |
| `core_auth` | `packages/core-auth/src/core_auth/` | FIPS 204 ML-DSA-65 keypairs, `KeyRing`/JWKS, strict `ML-DSA-65` JWTs (`aud`/`jti`), persistent revocation, canonical SHA-256, trust attestations |
| `core_ap2` | `packages/core-ap2/src/core_ap2/` | AP2 Intent -> Cart -> Payment mandate chaining, JWT signing & revocation checks |
| `core_ledger` | `packages/core-ledger/src/core_ledger/` | Decimal-safe `1e-6` micro-unit math, SHA-256 `payload_hash` + `(agent_id, idempotency_key)` scoping, `KeyedAsyncLock`/`KeyedThreadLock`, atomic SQLite, pooled sync & native async (`AsyncPostgresLedger`) PostgreSQL ledgers, schema migrations, `create_ledger()`, CSV export |
| `core_a2a` | `packages/core-a2a/src/core_a2a/` | UUID v7, A2A task state machine + async SSE streaming, `A2AClient`, memory/SQLite/PostgreSQL & `AsyncPostgresTaskStore`, signed anti-DNS-rebinding webhooks, Bearer auth |
| `core_mcp` | `packages/core-mcp/src/core_mcp/` | OAuth 2.1 RFC 9728 metadata, `TokenVerifier` (`MLDSAJWTVerifier`, `StaticAPIKeyVerifier`, `OAuth2IntrospectionVerifier`), control-plane `AdminSecretMiddleware` & `validate_agent_runtime_env`, scoped tools, stdio + Streamable HTTP server wrapper |
| `core_x402` | `packages/core-x402/src/core_x402/` | HTTP 402 wire codecs & universal v1/v2 challenge parser (`parse_x402_payment_requirement`), pattern routes, pre-signing policy hooks (`MaxAmountPolicyHook`, `AllowedDomainsPolicyHook`, `CompositePolicyHook`), `HTTPFacilitatorClient`, `EvmX402Settler` + EIP-3009/ERC-20 helpers (`[crypto]`), persistent `X402ReplayStore`, `httpx` client, ASGI middleware |
| `core_observability` | `packages/core-observability/src/core_observability/` | W3C `traceparent` + `x-correlation-id` ASGI middleware, structured JSON logging, optional OpenTelemetry span bridge |

Facade package: `src/agent_suite_oss/__init__.py` re-exports all seven `core_*` namespaces.

## 2. Clean Architecture Layering (Inside Every `core_*` Package)
Dependencies strictly point **inward**:

`interfaces/` -> `infrastructure/` & `application/` -> `domain/`

- **`domain/`**: Pure entities, Pydantic value objects, exceptions, deterministic rules, and `Protocol` ports (`ports.py`). **Forbidden imports:** `application`, `infrastructure`, `interfaces`, `fastapi`, `starlette`, `sqlite3`, `httpx`, `yaml`, `mcp`.
- **`application/`**: Framework-free orchestration/use-cases (`core_a2a.application.engine`, `core_ap2.application.signer`). Depends only on `domain/` (and pure shared-kernel domain/auth primitives). **Forbidden:** `infrastructure`, `interfaces`, `fastapi`, `starlette`, `sqlite3`, `httpx`, `mcp`.
- **`infrastructure/`**: Concrete persistence (`sqlite3`, `psycopg2`/`psycopg`), HTTP clients (`httpx`), webhook dispatchers, and post-quantum ML-DSA-65 codecs (`cryptography`). Implements domain `Protocol`s. **Forbidden:** `interfaces`, `fastapi`, `starlette`.
- **`interfaces/`**: FastAPI routers, ASGI middleware, dual-protocol composition, server facades (`A2AServer`, `DualTransportMCPServer`, `X402Middleware`).

Every package's top-level `__init__.py` is the **stable public facade** imported by downstream apps. Always re-export new public symbols in `core_<pkg>/__init__.py` (`__all__`).

## 3. Where to Implement New Features
- **New domain model, exception, money/hash rule, or `Protocol` port:** add to `packages/core-<pkg>/src/core_<pkg>/domain/`.
- **New A2A lifecycle rule or mandate signing flow:** add to `application/`.
- **New storage backend (e.g., PostgreSQL), facilitator, or HTTP client:** implement the corresponding `domain/ports.py` Protocol under `infrastructure/`.
- **New HTTP endpoint, middleware, or transport binding:** add to `interfaces/`.

## 4. Critical Rules & Invariants
1. **Zero product coupling:** Never import or mention `perkfold`, `huntline`, or `classloom` inside `agent-suite-oss` (enforced by `tests/test_platform_integration.py`).
2. **AST layer tests:** `tests/test_architecture.py` parses every file under `packages/core-*/src/` and fails on inward dependency violations.
3. **PEP 8 & Clean Code:** Ruff runs `E, W, F, I, N, UP, B, SIM, C90` with `max-complexity = 12` and `line-length = 100`. Keep functions short, shallow, and typed (`py.typed` present).
4. **Money safety:** Never accept `float` or `bool` in `core_ledger.to_micros`.
5. **Security:** Preserve `alg == "ML-DSA-65"` + required `exp` checks in `core_auth`, SSRF IP checks in `core_a2a.infrastructure.webhooks`, and forbidden auth arg checks in `core_mcp.domain.auth`.

## 5. Verification Commands
```bash
uv run ruff check src packages tests
uv run mypy
uv run pytest -v
uv build --offline
```
