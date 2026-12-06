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
