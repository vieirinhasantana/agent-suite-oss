"""Async HTTPX A2A client for Agent Card discovery, task lifecycle, polling, and SSE streaming."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from types import TracebackType
from typing import Any

import httpx
from core_observability import trace_headers

from core_a2a.domain.models import TERMINAL_STATES, AgentCard, TaskEnvelope, TaskRecord


class A2AClient:
    """Async client interacting with an A2A Agent Card and task endpoints."""

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str | None = None,
        headers: Mapping[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._bearer_token = bearer_token
        self._default_headers = dict(headers or {})
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            timeout=timeout,
        )

    async def __aenter__(self) -> A2AClient:
        if self._owns_client:
            await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._owns_client:
            await self._client.__aexit__(exc_type, exc_val, exc_tb)

    def _build_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        merged = {**trace_headers(), **self._default_headers}
        if self._bearer_token:
            merged.setdefault("Authorization", f"Bearer {self._bearer_token}")
        if extra:
            merged.update(extra)
        return merged

    async def discover_agent_card(self) -> AgentCard:
        """Fetch and validate /.well-known/agent-card.json."""
        resp = await self._client.get(
            "/.well-known/agent-card.json", headers=self._build_headers()
        )
        resp.raise_for_status()
        return AgentCard.model_validate(resp.json())

    async def submit_task(
        self,
        envelope: TaskEnvelope | Mapping[str, Any],
        *,
        async_mode: bool = False,
    ) -> TaskRecord:
        """Submit an A2A task synchronously (default) or asynchronously (?async_mode=true)."""
        payload = (
            envelope.model_dump(mode="json")
            if isinstance(envelope, TaskEnvelope)
            else dict(envelope)
        )
        params = {"async_mode": "true"} if async_mode else None
        resp = await self._client.post(
            "/a2a/tasks",
            json=payload,
            params=params,
            headers=self._build_headers(),
        )
        resp.raise_for_status()
        return TaskRecord.model_validate(resp.json())

    async def get_task(self, task_id: str) -> TaskRecord:
        """Retrieve a task record by ID."""
        resp = await self._client.get(f"/a2a/tasks/{task_id}", headers=self._build_headers())
        resp.raise_for_status()
        return TaskRecord.model_validate(resp.json())

    async def provide_input(
        self, task_id: str, input_data: Mapping[str, Any]
    ) -> TaskRecord:
        """Submit caller input to resume an input-required task."""
        resp = await self._client.post(
            f"/a2a/tasks/{task_id}/input",
            json={"input": dict(input_data)},
            headers=self._build_headers(),
        )
        resp.raise_for_status()
        return TaskRecord.model_validate(resp.json())

    async def cancel_task(self, task_id: str, *, reason: str | None = None) -> TaskRecord:
        """Cancel a non-terminal A2A task."""
        body = {"reason": reason} if reason is not None else {}
        resp = await self._client.post(
            f"/a2a/tasks/{task_id}/cancel",
            json=body,
            headers=self._build_headers(),
        )
        resp.raise_for_status()
        return TaskRecord.model_validate(resp.json())

    async def stream_task(self, task_id: str) -> AsyncIterator[TaskRecord]:
        """Consume Server-Sent Events from GET /a2a/tasks/{task_id}/events."""
        headers = self._build_headers({"Accept": "text/event-stream"})
        async with self._client.stream(
            "GET", f"/a2a/tasks/{task_id}/events", headers=headers
        ) as resp:
            resp.raise_for_status()
            data_lines: list[str] = []
            async for line in resp.aiter_lines():
                if line == "":
                    if data_lines:
                        raw = "\n".join(data_lines)
                        data_lines.clear()
                        yield TaskRecord.model_validate_json(raw)
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                yield TaskRecord.model_validate_json("\n".join(data_lines))

    async def poll_until_terminal(
        self,
        task_id: str,
        *,
        poll_interval: float = 0.05,
        timeout: float = 30.0,
    ) -> TaskRecord:
        """Poll GET /a2a/tasks/{task_id} until the task reaches a terminal state."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            record = await self.get_task(task_id)
            if record.state in TERMINAL_STATES:
                return record
            if loop.time() >= deadline:
                raise TimeoutError(f"Task {task_id!r} did not complete within {timeout}s")
            await asyncio.sleep(poll_interval)
