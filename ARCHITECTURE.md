# Architecture — `agent-suite-oss`

`agent-suite-oss` follows **Clean Architecture** and **Ports & Adapters (Hexagonal)** across all six core libraries (`core_auth`, `core_ap2`, `core_ledger`, `core_a2a`, `core_mcp`, `core_x402`).

## Dependency Rule

```text
+-------------------------------------------------------+
|  interfaces/    FastAPI routers, ASGI middleware,     |
|                 DualTransportMCPServer, A2AServer     |
+---------------------------+---------------------------+
                            | wires / invokes
          +-----------------+-----------------+
          v                                   v
+-------------------+               +-------------------+
|  application/     |               |  infrastructure/  |
|  A2ATaskEngine,   |               |  SQLite, httpx,   |
|  AP2 sign/verify  |               |  Postgres, ML-DSA |
+---------+---------+               +---------+---------+
          |                                   |
          +-----------------+-----------------+
                            v
              +---------------------------+
              |  domain/                  |
              |  Models, Value Objects,   |
              |  Exceptions, Pure Rules,  |
              |  Ports (Protocol)         |
              +---------------------------+
```

## Package Map

### `core_auth`
- `domain/`: `exceptions.py`, `hashing.py` (`canonical_json`, `canonical_sha256`), `models.py` (`TrustAttestationPayload`)
- `infrastructure/`: `keys.py` (`MLDSAKeyPair`, `load_public_key`), `jwt_codec.py` (`sign_jwt`, `verify_jwt`), `attestation.py` (`sign_attestation`, `verify_attestation`)

### `core_ap2`
- `domain/`: `models.py` (`MandateType`, `AP2MandatePayload`, `SignedMandate`), `chaining.py` (`create_intent_mandate`, `create_cart_mandate`, `create_payment_mandate`)
- `application/`: `signer.py` (`sign_mandate`, `verify_mandate`)

### `core_ledger`
- `domain/`: `exceptions.py`, `money.py` (`to_micros`, `from_micros`, `format_micros`), `models.py` (`Reservation`, `Transaction`, `Receipt`, `DailySpendSummary`), `ports.py` (`LedgerRepository`)
- `infrastructure/`: `sqlite_schema.py`, `sqlite_ledger.py` (`SQLiteLedger`), `postgres_connection.py`, `postgres_schema.py`, `postgres_ledger.py` (`PostgresLedger`), `factory.py` (`create_ledger`), `csv_exporter.py`

### `core_a2a`
- `domain/`: `uuid7.py`, `exceptions.py`, `models.py` (`AgentCard`, `TaskEnvelope`, `TaskRecord`, `TaskState`, `ALLOWED_TRANSITIONS`), `ports.py` (`TaskStore`, `TaskWebhookDispatcher`)
- `application/`: `engine.py` (`A2ATaskEngine`)
- `infrastructure/`: `memory_store.py` (`InMemoryTaskStore`), `sqlite_store.py` (`SQLiteTaskStore`), `postgres_store.py` (`PostgresTaskStore`, `create_task_store`), `webhooks.py` (`WebhookDispatcher`)
- `interfaces/`: `router.py` (`build_a2a_router`), `server.py` (`A2AServer`)

### `core_mcp`
- `domain/`: `auth.py` (`MCPAuthContext`, `get_current_auth`, `validate_tool_signature`)
- `interfaces/`: `middleware.py` (`MCPAuthMiddleware`), `server.py` (`DualTransportMCPServer`), `dual.py` (`create_dual_protocol_app`)

### `core_x402`
- `domain/`: `exceptions.py`, `models.py` (`PaymentRequirement`, `PaymentProof`, header codecs), `ports.py` (`PaymentVerifier`, `PaymentSettler`, `PaymentPolicyHook`), `policies.py` (`MaxAmountPolicyHook`)
- `infrastructure/`: `facilitator.py` (`InMemoryFacilitator`), `client.py` (`X402Client`, `X402Response`)
- `interfaces/`: `middleware.py` (`X402Middleware`, `X402RoutePrice`)
