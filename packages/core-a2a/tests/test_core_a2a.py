"""Unit tests for agent-suite-core-a2a."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from core_a2a import (
    A2AServer,
    InMemoryTaskStore,
    InputRequired,
    SQLiteTaskStore,
    TaskState,
    TaskStore,
    WebhookDispatcher,
    extract_uuid7_timestamp_ms,
    uuid7,
)
from fastapi import FastAPI


def _build_test_app(
    store: TaskStore, webhook_calls: list[dict[str, Any]] | None = None
) -> FastAPI:
    calls = webhook_calls if webhook_calls is not None else []

    def handler_transport(request: httpx.Request) -> httpx.Response:
        import json

        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"received": True})

    dispatcher = WebhookDispatcher(transport=httpx.MockTransport(handler_transport))
    a2a = A2AServer(
        name="TestAgent",
        description="A2A test service",
        url="https://example.local/a2a",
        version="1.2.3",
        auth_schemes=["bearer", "x402", "ap2-mandate"],
        store=store,
        webhook_dispatcher=dispatcher,
    )

    @a2a.skill(
        id="echo",
        name="Echo Skill",
        description="Echoes message",
        require_idempotency=True,
    )
    async def echo_skill(envelope: Any, task: Any) -> dict[str, Any]:
        return {"echo": envelope.input.get("message", "")}

    @a2a.skill(id="fail", name="Fail Skill", description="Raises an error")
    async def fail_skill(envelope: Any, task: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    @a2a.skill(id="needs-input", name="Needs Input", description="Requires human confirmation")
    async def input_skill(envelope: Any, task: Any) -> dict[str, Any] | InputRequired:
        if not envelope.input.get("confirmed"):
            return InputRequired(prompt="Confirm payment?", metadata={"step": 1})
        return {"confirmed": True, "amount": envelope.input.get("amount")}

    app = FastAPI()
    app.include_router(a2a.create_router())
    return app


def test_uuid7_monotonic_and_timestamp() -> None:
    ids = [uuid7() for _ in range(20)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 20
    ts = extract_uuid7_timestamp_ms(ids[0])
    assert ts > 1_700_000_000_000


async def test_agent_card_schema() -> None:
    app = _build_test_app(InMemoryTaskStore())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get("/.well-known/agent-card.json")
        assert resp.status_code == 200
        card = resp.json()
        assert card["name"] == "TestAgent"
        assert card["capabilities"] == {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": True,
        }
        assert card["authentication"]["schemes"] == ["bearer", "x402", "ap2-mandate"]
        assert card["defaultInputModes"] == ["application/json", "text/plain"]
        assert card["defaultOutputModes"] == ["application/json"]
        assert len(card["skills"]) == 3
        assert "inputSchema" in card["skills"][0]


@pytest.mark.parametrize("use_sqlite", [False, True])
async def test_task_lifecycle_idempotency_and_webhooks(
    use_sqlite: bool, tmp_path: Path
) -> None:
    store: TaskStore = (
        SQLiteTaskStore(tmp_path / "tasks.db") if use_sqlite else InMemoryTaskStore()
    )
    webhook_calls: list[dict[str, Any]] = []
    app = _build_test_app(store, webhook_calls=webhook_calls)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Missing required idempotency key -> 400
        bad = await client.post(
            "/a2a/tasks",
            json={
                "caller_agent_id": "caller-1",
                "skill_id": "echo",
                "input": {"message": "hi"},
            },
        )
        assert bad.status_code == 400

        # Valid submission + webhook delivery
        ok = await client.post(
            "/a2a/tasks",
            json={
                "caller_agent_id": "caller-1",
                "skill_id": "echo",
                "input": {"message": "hello"},
                "idempotency_key": "idem-echo-1",
                "webhook_url": "https://hooks.example.local/a2a",
            },
        )
        assert ok.status_code == 200
        task = ok.json()
        assert task["state"] == TaskState.COMPLETED.value
        assert task["output"] == {"echo": "hello"}
        assert [t["to_state"] for t in task["history"]] == ["submitted", "working", "completed"]
        assert len(webhook_calls) == 1
        assert webhook_calls[0]["task_id"] == task["task_id"]

        # Replay returns same task without extra webhook
        replay = await client.post(
            "/a2a/tasks",
            json={
                "caller_agent_id": "caller-1",
                "skill_id": "echo",
                "input": {"message": "hello"},
                "idempotency_key": "idem-echo-1",
            },
        )
        assert replay.status_code == 200
        assert replay.json()["task_id"] == task["task_id"]
        assert len(webhook_calls) == 1

        # Conflict on same idempotency_key with different input -> 409
        conflict = await client.post(
            "/a2a/tasks",
            json={
                "caller_agent_id": "caller-1",
                "skill_id": "echo",
                "input": {"message": "different"},
                "idempotency_key": "idem-echo-1",
            },
        )
        assert conflict.status_code == 409

        # Cancel terminal task -> 409
        cancel_done = await client.post(f"/a2a/tasks/{task['task_id']}/cancel")
        assert cancel_done.status_code == 409

        # Failed skill transitions to failed
        failed = await client.post(
            "/a2a/tasks",
            json={"caller_agent_id": "caller-1", "skill_id": "fail"},
        )
        assert failed.status_code == 200
        assert failed.json()["state"] == TaskState.FAILED.value
        assert "boom" in failed.json()["error"]


async def test_input_required_and_cancel_flow() -> None:
    app = _build_test_app(InMemoryTaskStore())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        paused = await client.post(
            "/a2a/tasks",
            json={
                "caller_agent_id": "caller-1",
                "skill_id": "needs-input",
                "input": {"amount": "42.00"},
            },
        )
        assert paused.status_code == 200
        task = paused.json()
        assert task["state"] == TaskState.INPUT_REQUIRED.value
        assert task["prompt"] == "Confirm payment?"

        resumed = await client.post(
            f"/a2a/tasks/{task['task_id']}/input",
            json={"input": {"confirmed": True}},
        )
        assert resumed.status_code == 200
        done = resumed.json()
        assert done["state"] == TaskState.COMPLETED.value
        assert done["output"] == {"confirmed": True, "amount": "42.00"}

        # Another paused task gets canceled cleanly
        paused2 = await client.post(
            "/a2a/tasks",
            json={"caller_agent_id": "caller-1", "skill_id": "needs-input"},
        )
        tid2 = paused2.json()["task_id"]
        canceled = await client.post(
            f"/a2a/tasks/{tid2}/cancel", json={"reason": "user declined"}
        )
        assert canceled.status_code == 200
        assert canceled.json()["state"] == TaskState.CANCELED.value


async def test_webhook_dispatcher_blocks_unsafe_urls() -> None:
    from datetime import UTC, datetime

    from core_a2a import TaskRecord

    dispatcher = WebhookDispatcher()
    now = datetime.now(UTC)
    for bad_url in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data"):
        rec = TaskRecord(
            task_id=uuid7(),
            context_id=uuid7(),
            caller_agent_id="c1",
            skill_id="echo",
            state=TaskState.COMPLETED,
            webhook_url=bad_url,
            created_at=now,
            updated_at=now,
        )
        assert await dispatcher.dispatch(rec) is False



async def test_a2a_client_async_sse_auth_and_hardened_webhooks() -> None:
    import asyncio
    from datetime import UTC, datetime

    from core_a2a import (
        A2AClient,
        MLDSAA2ATokenVerifier,
        TaskEnvelope,
        TaskRecord,
        verify_webhook_signature,
    )
    from core_auth import KeyRing, MLDSAKeyPair, sign_jwt

    # 1. Anti-DNS-rebinding, ML-DSA-65 + HMAC webhook signatures, and retry with backoff
    kp_webhook = MLDSAKeyPair.generate()
    attempts = 0
    captured_headers: list[dict[str, str]] = []
    captured_bodies: list[bytes] = []
    delays: list[float] = []

    def retry_transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        captured_headers.append(dict(request.headers))
        captured_bodies.append(request.content)
        if attempts < 2:
            return httpx.Response(503, json={"retry": True})
        return httpx.Response(200, json={"ok": True})

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    # DNS rebinding attempt must be blocked when allow_private_hosts=False
    rebinding_dispatcher = WebhookDispatcher(
        allow_private_hosts=False,
        dns_resolver=lambda _host: ["127.0.0.1"],
    )
    now = datetime.now(UTC)
    sample_rec = TaskRecord(
        task_id=uuid7(),
        context_id=uuid7(),
        caller_agent_id="caller-1",
        skill_id="slow",
        state=TaskState.COMPLETED,
        webhook_url="https://attacker.example.com/hook",
        created_at=now,
        updated_at=now,
    )
    assert await rebinding_dispatcher.dispatch(sample_rec) is False

    signed_dispatcher = WebhookDispatcher(
        transport=httpx.MockTransport(retry_transport),
        signing_key=kp_webhook,
        hmac_secret="hook-hmac-secret",
        max_retries=2,
        backoff_base_seconds=0.1,
        sleep=fake_sleep,
    )
    assert await signed_dispatcher.dispatch(sample_rec) is True
    assert attempts == 2
    assert delays == [0.1]
    assert (
        verify_webhook_signature(
            captured_bodies[-1],
            captured_headers[-1],
            public_key=kp_webhook,
            hmac_secret="hook-hmac-secret",
        )
        is True
    )
    assert (
        verify_webhook_signature(
            captured_bodies[-1],
            captured_headers[-1],
            public_key=kp_webhook,
            hmac_secret="wrong-secret",
        )
        is False
    )

    # 2. A2AClient + Bearer Auth + async_mode + SSE streaming
    issuer_kp = MLDSAKeyPair.generate()
    ring = KeyRing(active=issuer_kp)
    verifier = MLDSAA2ATokenVerifier(
        ring, expected_issuer="auth.local", expected_audience="a2a-api"
    )
    a2a = A2AServer(
        name="AsyncAuthAgent",
        description="Supports Bearer auth, async tasks, and SSE events",
        url="https://example.local/a2a",
        auth_verifier=verifier,
        require_auth=True,
    )

    @a2a.skill(id="slow-work", name="Slow Work", description="Completes asynchronously")
    async def slow_work(envelope: TaskEnvelope, task: TaskRecord) -> dict[str, Any]:
        await asyncio.sleep(0.02)
        return {"done": envelope.input.get("job")}

    app = FastAPI()
    app.include_router(a2a.create_router())

    good_jwt = sign_jwt(
        {"agent_id": "trusted-buyer"},
        issuer_kp,
        issuer="auth.local",
        subject="trusted-buyer",
        audience="a2a-api",
    )

    transport = httpx.ASGITransport(app=app)
    # Missing token rejected with 401; spoofed caller_agent_id rejected with 403
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as raw:
        r_401 = await raw.post(
            "/a2a/tasks",
            json={"caller_agent_id": "trusted-buyer", "skill_id": "slow-work"},
        )
        assert r_401.status_code == 401

        r_403 = await raw.post(
            "/a2a/tasks",
            headers={"Authorization": f"Bearer {good_jwt}"},
            json={"caller_agent_id": "impersonator", "skill_id": "slow-work"},
        )
        assert r_403.status_code == 403

    async with A2AClient(
        "http://testserver",
        bearer_token=good_jwt,
        transport=transport,
    ) as client:
        card = await client.discover_agent_card()
        assert card.name == "AsyncAuthAgent"

        submitted = await client.submit_task(
            TaskEnvelope(
                caller_agent_id="trusted-buyer",
                skill_id="slow-work",
                input={"job": "report-9"},
            ),
            async_mode=True,
        )
        assert submitted.state == TaskState.SUBMITTED

        events = [ev.state async for ev in client.stream_task(submitted.task_id)]
        assert TaskState.COMPLETED in events

        final_rec = await client.poll_until_terminal(submitted.task_id)
        assert final_rec.state == TaskState.COMPLETED
        assert final_rec.output == {"done": "report-9"}
        await a2a.wait_for_background_tasks()



async def test_a2a_sync_skills_run_concurrently_without_blocking_event_loop() -> None:
    import asyncio
    import time

    from core_a2a import TaskEnvelope, TaskRecord

    webhook_calls = 0

    def hook_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal webhook_calls
        webhook_calls += 1
        return httpx.Response(200, json={"ok": True})

    dispatcher = WebhookDispatcher(transport=httpx.MockTransport(hook_handler))
    a2a = A2AServer(
        name="ConcurrentSyncSkillAgent",
        description="Tests thread-offloaded sync skill handlers",
        url="https://example.local/a2a",
        webhook_dispatcher=dispatcher,
    )

    @a2a.skill(id="blocking-sync", name="Blocking Sync", description="Sleeps synchronously")
    def blocking_sync_skill(envelope: TaskEnvelope, task: TaskRecord) -> dict[str, Any]:
        time.sleep(0.08)
        return {"idx": envelope.input["idx"]}

    t0 = time.monotonic()
    records = await asyncio.gather(
        *(
            a2a.submit_task(
                TaskEnvelope(
                    caller_agent_id="caller-sync",
                    skill_id="blocking-sync",
                    input={"idx": i},
                    webhook_url="https://example.local/cb",
                )
            )
            for i in range(4)
        )
    )
    elapsed = time.monotonic() - t0
    await dispatcher.aclose()

    assert [r.output for r in records] == [{"idx": i} for i in range(4)]
    assert all(r.state == TaskState.COMPLETED for r in records)
    assert webhook_calls == 4
    # 4 x 0.08s serial would be >= 0.32s; running in threads must finish well under 0.25s
    assert elapsed < 0.25



async def test_a2a_lifespan_shutdown_hooks_and_deduplicated_sse() -> None:
    from core_a2a import A2AClient, TaskEnvelope, TaskRecord
    from core_mcp import DualTransportMCPServer, create_dual_protocol_app

    a2a = A2AServer(
        name="ShutdownTestAgent",
        description="Tests shutdown hooks and deduplicated SSE",
        url="https://example.local/a2a",
    )

    @a2a.skill(id="quick", name="Quick", description="Completes cleanly")
    async def quick_skill(envelope: TaskEnvelope, task: TaskRecord) -> dict[str, Any]:
        return {"ok": True}

    mcp = DualTransportMCPServer("shutdown-mcp")
    shutdown_called = False

    async def on_shutdown_hook() -> None:
        nonlocal shutdown_called
        shutdown_called = True
        await a2a.aclose()

    app = create_dual_protocol_app(
        title="ShutdownTest",
        mcp_server=mcp,
        a2a_router=a2a.create_router(),
        on_shutdown=[on_shutdown_hook],
    )

    async with (
        app.router.lifespan_context(app),
        A2AClient(
            "http://testserver", transport=httpx.ASGITransport(app=app)
        ) as client,
    ):
        rec = await client.submit_task(TaskEnvelope(caller_agent_id="c1", skill_id="quick"))
        streamed = [ev async for ev in client.stream_task(rec.task_id)]
        assert len(streamed) == 1
        assert streamed[0].state == TaskState.COMPLETED

    assert shutdown_called is True


async def test_a2a_static_and_composite_verifiers_and_api_key_header() -> None:
    from core_a2a import (
        CompositeA2ATokenVerifier,
        StaticA2ATokenVerifier,
        TaskEnvelope,
        TaskRecord,
        build_a2a_token_verifier,
    )
    from core_auth import MLDSAKeyPair, sign_jwt

    assert build_a2a_token_verifier() is None

    kp = MLDSAKeyPair.generate()
    verifier = build_a2a_token_verifier(
        api_keys=["sk-ops-1"],
        jwt_public_key=kp,
        jwt_issuer="iss.local",
        jwt_audience="aud.local",
    )
    assert isinstance(verifier, CompositeA2ATokenVerifier)
    assert isinstance(StaticA2ATokenVerifier.from_api_keys(["sk-1"]), StaticA2ATokenVerifier)

    a2a = A2AServer(
        name="HardenedA2A",
        description="API key + JWT",
        url="https://example.local/a2a",
        auth_verifier=verifier,
        require_auth=True,
    )

    @a2a.skill(id="echo", name="Echo", description="Echo input")
    async def echo_skill(envelope: TaskEnvelope, task: TaskRecord) -> dict[str, Any]:
        return {"caller": envelope.caller_agent_id}

    app = FastAPI()
    app.include_router(a2a.create_router())

    jwt_tok = sign_jwt(
        {"agent_id": "jwt-agent"},
        kp,
        issuer="iss.local",
        subject="jwt-agent",
        audience="aud.local",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        no_auth = await client.post(
            "/a2a/tasks",
            json={"caller_agent_id": "any-agent", "skill_id": "echo"},
        )
        assert no_auth.status_code == 401

        api_key_ok = await client.post(
            "/a2a/tasks",
            headers={"X-API-Key": "sk-ops-1"},
            json={"caller_agent_id": "any-agent", "skill_id": "echo"},
        )
        assert api_key_ok.status_code == 200
        assert api_key_ok.json()["output"] == {"caller": "any-agent"}

        jwt_mismatch = await client.post(
            "/a2a/tasks",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"caller_agent_id": "other-agent", "skill_id": "echo"},
        )
        assert jwt_mismatch.status_code == 403

        jwt_ok = await client.post(
            "/a2a/tasks",
            headers={"Authorization": f"Bearer {jwt_tok}"},
            json={"caller_agent_id": "jwt-agent", "skill_id": "echo"},
        )
        assert jwt_ok.status_code == 200
