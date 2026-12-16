"""Unit tests for agent-suite-core-mcp."""

import httpx
import pytest
from core_mcp import (
    DualTransportMCPServer,
    create_dual_protocol_app,
    get_current_auth,
    resolve_auth_from_env,
    resolve_auth_from_headers,
    validate_tool_signature,
)


def test_validate_tool_signature_rejects_auth_arguments() -> None:
    def good_tool(query: str, limit: int = 10) -> dict[str, object]:
        return {"query": query, "limit": limit}

    validate_tool_signature(good_tool)

    def bad_api_key_tool(query: str, api_key: str) -> str:
        return query

    def bad_bearer_tool(bearer_token: str) -> str:
        return bearer_token

    def bad_auth_tool(authorization: str) -> str:
        return authorization

    for bad_fn in (bad_api_key_tool, bad_bearer_tool, bad_auth_tool):
        with pytest.raises(ValueError, match="must not declare credential parameters"):
            validate_tool_signature(bad_fn)


def test_auth_resolution_from_env_and_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_SUITE_AGENT_ID", "stdio-agent-01")
    monkeypatch.setenv("AGENT_SUITE_ORG_ID", "org-42")
    monkeypatch.setenv("AGENT_SUITE_API_KEY", "local-dev-key")

    env_ctx = resolve_auth_from_env()
    assert env_ctx.transport == "stdio"
    assert env_ctx.agent_id == "stdio-agent-01"
    assert env_ctx.org_id == "org-42"
    assert env_ctx.api_key == "local-dev-key"

    hdr_ctx = resolve_auth_from_headers(
        {
            "X-Agent-Id": "http-agent-99",
            "X-Org-Id": "org-7",
            "Authorization": "Bearer tok-xyz",
        }
    )
    assert hdr_ctx.transport == "streamable-http"
    assert hdr_ctx.agent_id == "http-agent-99"
    assert hdr_ctx.org_id == "org-7"
    assert hdr_ctx.bearer_token == "tok-xyz"


async def test_streamable_http_mcp_and_health() -> None:
    mcp = DualTransportMCPServer("test-mcp-service")

    @mcp.tool()
    def whoami(note: str = "ping") -> dict[str, str | None]:
        auth = get_current_auth()
        return {
            "note": note,
            "agent_id": auth.agent_id if auth else None,
            "bearer_token": auth.bearer_token if auth else None,
            "transport": auth.transport if auth else None,
        }

    app = create_dual_protocol_app(
        title="Test Dual Service",
        version="0.2.0",
        mcp_server=mcp,
    )

    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "X-Agent-Id": "agent-http-1",
        "Authorization": "Bearer secret-jwt",
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "service": "Test Dual Service",
            "version": "0.2.0",
        }

        init_resp = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        init_data = init_resp.json()
        assert init_data["result"]["serverInfo"]["name"] == "test-mcp-service"

        call_resp = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "whoami", "arguments": {"note": "hello"}},
            },
        )
        assert call_resp.status_code == 200
        call_data = call_resp.json()
        structured = call_data["result"].get("structuredContent")
        if structured is None:
            import json

            structured = json.loads(call_data["result"]["content"][0]["text"])
        assert structured == {
            "note": "hello",
            "agent_id": "agent-http-1",
            "bearer_token": "secret-jwt",
            "transport": "streamable-http",
        }



async def test_mcp_oauth_metadata_jwt_verification_scopes_and_introspection() -> None:
    import json

    from core_auth import KeyRing, MLDSAKeyPair, sign_jwt
    from core_mcp import (
        MCPAuthContext,
        MLDSAJWTVerifier,
        OAuth2IntrospectionVerifier,
        OAuthProtectedResourceMetadata,
        StaticAPIKeyVerifier,
    )

    kp = MLDSAKeyPair.generate()
    ring = KeyRing(active=kp)
    verifier = MLDSAJWTVerifier(
        ring,
        expected_issuer="https://auth.example.com",
        expected_audience="https://mcp.example.com",
    )
    metadata = OAuthProtectedResourceMetadata(
        resource="https://mcp.example.com",
        authorization_servers=["https://auth.example.com"],
        scopes_supported=["mcp:read", "mcp:spend"],
    )

    mcp = DualTransportMCPServer(
        "secured-mcp",
        token_verifier=verifier,
        require_auth=True,
        oauth_metadata=metadata,
        required_scopes=["mcp:read"],
        enable_dns_rebinding_protection=True,
        allowed_hosts=["testserver", "localhost"],
    )

    @mcp.tool(required_scopes=["mcp:spend"])
    def spend_tool(amount: str) -> dict[str, object]:
        auth = get_current_auth()
        return {
            "amount": amount,
            "subject": auth.subject if auth else None,
            "agent_id": auth.agent_id if auth else None,
            "authenticated": auth.authenticated if auth else False,
        }

    app = create_dual_protocol_app(
        title="Secured MCP",
        version="0.3.0",
        mcp_server=mcp,
        key_ring=ring,
    )

    read_only_jwt = sign_jwt(
        {"scope": "mcp:read", "agent_id": "verified-agent"},
        kp,
        issuer="https://auth.example.com",
        subject="user-1",
        audience="https://mcp.example.com",
    )
    spend_jwt = sign_jwt(
        {"scope": "mcp:read mcp:spend", "agent_id": "verified-agent"},
        kp,
        issuer="https://auth.example.com",
        subject="user-1",
        audience="https://mcp.example.com",
    )

    base_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        prm = await client.get("/.well-known/oauth-protected-resource")
        assert prm.status_code == 200
        assert prm.json()["authorization_servers"] == ["https://auth.example.com"]

        jwks = await client.get("/.well-known/jwks.json")
        assert jwks.status_code == 200
        assert len(jwks.json()["keys"]) == 1

        unauth = await client.post("/mcp", headers=base_headers, json={"jsonrpc": "2.0"})
        assert unauth.status_code == 401
        assert "resource_metadata=" in unauth.headers["www-authenticate"]

        # Valid JWT without mcp:spend can pass middleware (mcp:read) but fails tool scope guard
        call_denied = await client.post(
            "/mcp",
            headers={**base_headers, "Authorization": f"Bearer {read_only_jwt}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "spend_tool", "arguments": {"amount": "10.00"}},
            },
        )
        assert call_denied.status_code == 200
        assert call_denied.json()["result"]["isError"] is True

        # Spoofed X-Agent-Id must NOT override verified JWT agent_id
        call_ok = await client.post(
            "/mcp",
            headers={
                **base_headers,
                "Authorization": f"Bearer {spend_jwt}",
                "X-Agent-Id": "attacker-spoofed",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "spend_tool", "arguments": {"amount": "10.00"}},
            },
        )
        assert call_ok.status_code == 200
        result = call_ok.json()["result"]
        assert not result.get("isError")
        payload = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        assert payload == {
            "amount": "10.00",
            "subject": "user-1",
            "agent_id": "verified-agent",
            "authenticated": True,
        }

    # Test StaticAPIKeyVerifier & OAuth2IntrospectionVerifier directly
    api_verifier = StaticAPIKeyVerifier(
        {"sk-prod-1": MCPAuthContext(agent_id="svc-1", scopes=("mcp:read",))}
    )
    ctx_api = await api_verifier.verify_token("sk-prod-1")
    assert ctx_api is not None and ctx_api.authenticated is True and ctx_api.agent_id == "svc-1"
    assert await api_verifier.verify_token("wrong") is None

    def introspect_handler(request: httpx.Request) -> httpx.Response:
        if b"token=good-tok" in request.content:
            return httpx.Response(
                200,
                json={"active": True, "sub": "oauth-sub", "scope": "mcp:read mcp:spend"},
            )
        return httpx.Response(200, json={"active": False})

    introspector = OAuth2IntrospectionVerifier(
        "https://auth.example.com/introspect",
        client_id="cid",
        client_secret="csec",
        transport=httpx.MockTransport(introspect_handler),
    )
    ok_ctx = await introspector.verify_token("good-tok")
    assert ok_ctx is not None
    assert ok_ctx.subject == "oauth-sub"
    assert ok_ctx.scopes == ("mcp:read", "mcp:spend")
    assert await introspector.verify_token("bad-tok") is None


async def test_mcp_hardening_ready_metrics_cors_ratelimit_bodysize_and_composite() -> None:
    from core_auth import MLDSAKeyPair, sign_jwt
    from core_mcp import (
        CompositeTokenVerifier,
        DualTransportMCPServer,
        build_mcp_token_verifier,
        create_dual_protocol_app,
    )
    from fastapi import APIRouter, Request

    assert build_mcp_token_verifier() is None

    kp = MLDSAKeyPair.generate()
    verifier = build_mcp_token_verifier(
        api_keys=["sk-ops-secret"],
        jwt_public_key=kp,
        jwt_issuer="iss.local",
        jwt_audience="mcp-aud",
        default_agent_id="ops-agent",
        default_org_id="ops-org",
    )
    assert isinstance(verifier, CompositeTokenVerifier)

    mcp = DualTransportMCPServer(
        "hardened-mcp",
        token_verifier=verifier,
        require_auth=True,
        protected_paths=("/mcp", "/oss"),
    )

    @mcp.tool()
    def ping() -> str:
        return "pong"

    oss = APIRouter(prefix="/oss")

    @oss.post("/echo")
    async def oss_echo(request: Request) -> dict[str, object]:
        body = await request.json()
        return {"echo": body}

    db_healthy = True

    def check_db() -> bool:
        return db_healthy

    app = create_dual_protocol_app(
        title="HardenedMCP",
        mcp_server=mcp,
        extra_routers=[oss],
        readiness_checks={"database": check_db},
        cors_allow_origins=["https://console.example.com"],
        rate_limit_rpm=2,
        rate_limit_burst=2,
        max_request_body_bytes=64,
    )

    jwt_tok = sign_jwt(
        {"agent_id": "jwt-worker", "org_id": "org-jwt"},
        kp,
        issuer="iss.local",
        subject="jwt-worker",
        audience="mcp-aud",
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        # /ready healthy -> 200 and security headers present
        r_ready = await client.get("/ready")
        assert r_ready.status_code == 200
        assert r_ready.json()["status"] == "ready"
        assert r_ready.headers["x-content-type-options"] == "nosniff"
        assert r_ready.headers["x-frame-options"] == "DENY"

        # /ready failing -> 503 (exempt from rate limit!)
        db_healthy = False
        r_not_ready = await client.get("/ready")
        assert r_not_ready.status_code == 503
        assert r_not_ready.json()["status"] == "not_ready"
        db_healthy = True

        # Protected /oss route rejects missing auth -> 401
        r_unauth = await client.post("/oss/echo", json={"k": 1})
        assert r_unauth.status_code == 401

        # API key succeeds on /oss/echo (CORS header reflected too)
        r_api = await client.post(
            "/oss/echo",
            headers={
                "X-API-Key": "sk-ops-secret",
                "Origin": "https://console.example.com",
            },
            json={"k": 1},
        )
        assert r_api.status_code == 200
        assert r_api.headers["access-control-allow-origin"] == "https://console.example.com"
        assert r_api.headers["x-ratelimit-limit"] == "2"

        # Oversized body rejected with 413 (use JWT caller key to isolate rate limit)
        r_too_big = await client.post(
            "/oss/echo",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"data": "x" * 100},
        )
        assert r_too_big.status_code == 413

        # Consume remaining token then trigger rate limit (limit=2) for jwt_tok caller
        r_jwt_1 = await client.post(
            "/oss/echo",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"ok": 1},
        )
        assert r_jwt_1.status_code == 200
        r_jwt_2 = await client.post(
            "/oss/echo",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"ok": 2},
        )
        assert r_jwt_2.status_code == 429
        assert "retry-after" in r_jwt_2.headers

        # /metrics renders Prometheus metrics
        r_metrics = await client.get("/metrics")
        assert r_metrics.status_code == 200
        assert "agent_suite_http_requests_total" in r_metrics.text
        assert "/oss/echo" in r_metrics.text


async def test_control_plane_admin_secret_isolation_and_agent_env_guard() -> None:
    from core_mcp import (
        DualTransportMCPServer,
        build_mcp_token_verifier,
        create_dual_protocol_app,
        is_admin_authenticated,
        validate_admin_secret,
        validate_agent_runtime_env,
    )
    from fastapi import APIRouter, Request

    with pytest.raises(ValueError, match="required"):
        validate_admin_secret("")
    with pytest.raises(ValueError, match="must not match"):
        validate_admin_secret("sk-agent-1", agent_credentials=["sk-agent-1"])
    assert validate_admin_secret("adm-secret-1", agent_credentials=["sk-agent-1"]) == "adm-secret-1"

    validate_agent_runtime_env({"AGENT_SUITE_API_KEY": "sk-agent-1", "MCP_URL": "http://localhost"})
    with pytest.raises(ValueError, match="EVM_PRIVATE_KEY"):
        validate_agent_runtime_env({"EVM_PRIVATE_KEY": "0x1234"})
    with pytest.raises(ValueError, match="APP_ADMIN_SECRET"):
        validate_agent_runtime_env({"APP_ADMIN_SECRET": "top-secret"})

    verifier = build_mcp_token_verifier(
        api_keys=["sk-agent-1"],
        default_agent_id="worker-01",
    )
    mcp = DualTransportMCPServer(
        "isolated-control-plane",
        token_verifier=verifier,
        require_auth=True,
        protected_paths=("/mcp",),
    )

    @mcp.tool()
    def status_tool() -> str:
        return "ok"

    admin = APIRouter(prefix="/admin")

    @admin.post("/kill-switch")
    async def kill_switch(request: Request) -> dict[str, bool]:
        return {"admin": is_admin_authenticated(request)}

    app = create_dual_protocol_app(
        title="IsolatedControlPlane",
        mcp_server=mcp,
        extra_routers=[admin],
        admin_secret="adm-secret-1",
        admin_path_prefixes=("/admin",),
        enforce_admin_routes=True,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        r_no_auth = await client.post("/admin/kill-switch")
        assert r_no_auth.status_code == 401

        r_agent_tok = await client.post(
            "/admin/kill-switch",
            headers={"Authorization": "Bearer sk-agent-1"},
        )
        assert r_agent_tok.status_code == 401

        r_admin_ok = await client.post(
            "/admin/kill-switch",
            headers={"Authorization": "Bearer adm-secret-1"},
        )
        assert r_admin_ok.status_code == 200
        assert r_admin_ok.json() == {"admin": True}
