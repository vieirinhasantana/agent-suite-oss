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
