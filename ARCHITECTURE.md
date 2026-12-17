# Architecture — `agent-suite-oss`

`agent-suite-oss` follows **Clean Architecture** and **Ports & Adapters (Hexagonal)** across all seven core libraries (`core_auth`, `core_ap2`, `core_ledger`, `core_a2a`, `core_mcp`, `core_observability`, `core_x402`).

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
- `domain/`: `exceptions.py`, `hashing.py` (`canonical_json`, `canonical_sha256`), `models.py` (`TrustAttestationPayload`), `ports.py` (`RevocationStore`, `JtiReplayStore`)
- `infrastructure/`: `keys.py` (`MLDSAKeyPair`, `KeyRing`, `load_public_key`, `load_public_key_from_jwk`), `jwt_codec.py` (`sign_jwt`, `verify_jwt`, `extract_unverified_kid`), `revocation.py` (`InMemoryRevocationStore`, `SQLiteRevocationStore`, `PostgresRevocationStore`, `InMemoryJtiStore`, `SQLiteJtiStore`), `attestation.py` (`sign_attestation`, `verify_attestation`)
- `interfaces/`: `jwks.py` (`build_jwks_router`)

### `core_ap2`
- `domain/`: `models.py` (`MandateType`, `AP2MandatePayload`, `SignedMandate`), `chaining.py` (`create_intent_mandate`, `create_cart_mandate`, `create_payment_mandate`)
- `application/`: `signer.py` (`sign_mandate`, `verify_mandate`)

### `core_ledger`
- `domain/`: `exceptions.py` (`DuplicateIntentWindowError`), `locks.py` (`KeyedAsyncLock`, `KeyedThreadLock`), `money.py` (`to_micros`, `from_micros`, `format_micros`), `models.py` (`Reservation`, `ReservationStatus`, `Transaction`, `Receipt`, `DailySpendSummary`, `compute_ledger_payload_hash`), `ports.py` (`LedgerRepository`, `AsyncLedgerRepository`)
- `infrastructure/`: `migrations.py`, `sqlite_schema.py`, `sqlite_ledger.py` (`SQLiteLedger`), `postgres_connection.py` (`PostgresConnectionPool`), `postgres_schema.py`, `postgres_ledger.py` (`PostgresLedger`), `async_postgres.py` (`AsyncPostgresConnectionPool`, `AsyncPostgresLedger`), `factory.py`, `csv_exporter.py`

### `core_a2a`
- `domain/`: `uuid7.py`, `exceptions.py`, `models.py` (`AgentCard`, `TaskEnvelope`, `TaskRecord`, `TaskState`, `ALLOWED_TRANSITIONS`), `ports.py` (`TaskStore`, `AsyncTaskStore`, `TaskWebhookDispatcher`, `A2ATokenVerifier`)
- `application/`: `engine.py` (`A2ATaskEngine` with async background execution & bounded deduplicated SSE)
- `infrastructure/`: `memory_store.py`, `sqlite_store.py`, `postgres_store.py` (`PostgresTaskStore`, `create_task_store`), `async_postgres_store.py` (`AsyncPostgresTaskStore`), `webhooks.py` (`WebhookDispatcher`, `verify_webhook_signature`), `auth_verifier.py` (`MLDSAA2ATokenVerifier`), `client.py` (`A2AClient`)
- `interfaces/`: `router.py` (`build_a2a_router`), `server.py` (`A2AServer`)

### `core_mcp`
- `domain/`: `auth.py` (`MCPAuthContext`, `OAuthProtectedResourceMetadata`, `get_current_auth`, `has_required_scopes`, `validate_tool_signature`, `verify_admin_bearer_token`, `validate_admin_secret`, `validate_agent_runtime_env`), `ports.py` (`TokenVerifier`)
- `infrastructure/`: `verifiers.py` (`MLDSAJWTVerifier`, `StaticAPIKeyVerifier`, `OAuth2IntrospectionVerifier`)
- `interfaces/`: `middleware.py` (`MCPAuthMiddleware`), `hardening.py` (`AdminSecretMiddleware`, `is_admin_authenticated`, `RateLimitMiddleware`, `MaxBodySizeMiddleware`, `SecurityHeadersMiddleware`), `server.py` (`DualTransportMCPServer`), `dual.py` (`create_dual_protocol_app`)

### `core_x402`
- `domain/`: `exceptions.py`, `models.py` (`PaymentRequirement`, `PaymentProof`, `PaymentSettlementResult`, header codecs), `challenge_parser.py` (`parse_x402_challenge`, `HEADER_PAYMENT_REQUIRED_V2`), `ports.py` (`PaymentVerifier`, `PaymentSettler`, `PaymentPolicyHook`, `X402ReplayStore`), `policies.py` (`MaxAmountPolicyHook`, `AllowedDomainsPolicyHook`, `CompositePolicyHook`)
- `infrastructure/`: `replay_store.py` (`InMemoryX402ReplayStore`, `SQLiteX402ReplayStore`, `PostgresX402ReplayStore`, `create_x402_replay_store`), `facilitator.py` (`InMemoryFacilitator`, `HTTPFacilitatorClient`), `evm_settler.py` (`EvmX402Settler`, `sign_eip3009_authorization`, `EVM_NETWORKS`, `EvmNetworkConfig`, `EvmErc20Sender`, `EvmErc20TransferResult`, `encode_erc20_transfer_data`, `is_valid_evm_address`, `micros_to_token_base_units`, `resolve_evm_network_config` via optional `[crypto]` extra), `client.py` (`X402Client`, `X402Response`, `parse_x402_payment_requirement`)
- `interfaces/`: `middleware.py` (`X402Middleware`, `X402RoutePrice`)

### `core_observability`
- `domain/`: `context.py` (`TraceContext`, `parse_traceparent`, `format_traceparent`, `bind_trace_context`, `trace_headers`)
- `infrastructure/`: `logging.py` (`JsonLogFormatter`, `configure_structured_logging`), `otel.py` (`start_span`)
- `interfaces/`: `middleware.py` (`ObservabilityMiddleware`)
