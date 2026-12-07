"""Unit tests for agent-suite-core-observability."""

from __future__ import annotations

import io
import json
import logging

import httpx
from core_observability import (
    CORRELATION_HEADER,
    TRACE_HEADER,
    ObservabilityMiddleware,
    bind_trace_context,
    configure_structured_logging,
    create_trace_context,
    format_traceparent,
    get_trace_context,
    parse_traceparent,
    start_span,
    trace_headers,
)
from fastapi import FastAPI


def test_traceparent_parsing_formatting_and_json_logging() -> None:
    raw = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    parsed = parse_traceparent(raw)
    assert parsed == ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7", True)
    assert parse_traceparent("invalid-header") is None
    assert parse_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01") is None

    stream = io.StringIO()
    logger = configure_structured_logging(
        logger_name="agent_suite.test_obs",
        level=logging.INFO,
        stream=stream,
    )

    ctx = create_trace_context(traceparent=raw, correlation_id="corr-123", agent_id="agent-obs")
    with bind_trace_context(ctx=ctx):
        assert get_trace_context() == ctx
        hdrs = trace_headers()
        assert hdrs[CORRELATION_HEADER] == "corr-123"
        assert hdrs[TRACE_HEADER] == format_traceparent(ctx)

        with start_span("child-op", attributes={"op": "unit"}, task_id="task-7") as child:
            assert child.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
            assert child.parent_span_id == ctx.span_id
            assert child.span_id != ctx.span_id
            assert child.task_id == "task-7"
            logger.info("inside span")

    line = json.loads(stream.getvalue().strip())
    assert line["message"] == "inside span"
    assert line["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert line["correlation_id"] == "corr-123"
    assert line["agent_id"] == "agent-obs"
    assert line["task_id"] == "task-7"


async def test_observability_middleware_propagates_headers() -> None:
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)

    @app.get("/ping")
    async def ping() -> dict[str, str | None]:
        ctx = get_trace_context()
        return {
            "trace_id": ctx.trace_id if ctx else None,
            "correlation_id": ctx.correlation_id if ctx else None,
            "agent_id": ctx.agent_id if ctx else None,
        }

    incoming_trace_id = "11111111111111112222222222222222"
    incoming = f"00-{incoming_trace_id}-3333333333333333-01"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get(
            "/ping",
            headers={
                TRACE_HEADER: incoming,
                CORRELATION_HEADER: "req-corr-99",
                "X-Agent-Id": "agent-99",
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "trace_id": incoming_trace_id,
            "correlation_id": "req-corr-99",
            "agent_id": "agent-99",
        }
        assert resp.headers[CORRELATION_HEADER] == "req-corr-99"
        parsed = parse_traceparent(resp.headers[TRACE_HEADER])
        assert parsed is not None
        assert parsed[0] == incoming_trace_id
        assert parsed[1] != "3333333333333333"


async def test_metrics_registry_normalization_and_middleware() -> None:
    from core_observability import MetricsRegistry, normalize_metric_path

    assert normalize_metric_path("/") == "/"
    assert normalize_metric_path("/a2a/tasks/0193a8f1-1b2c-7d3e-8f4a-123456789abc/events") == (
        "/a2a/tasks/:id/events"
    )
    assert normalize_metric_path("/oss/approvals/apr-123/decision") == (
        "/oss/approvals/:id/decision"
    )
    assert normalize_metric_path("/items/42") == "/items/:id"

    registry = MetricsRegistry()
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware, metrics=registry)

    @app.get("/a2a/tasks/{task_id}")
    async def get_task(task_id: str) -> dict[str, str]:
        return {"task_id": task_id}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r1 = await client.get("/a2a/tasks/task-101")
        r2 = await client.get("/a2a/tasks/task-202")
        assert r1.status_code == 200 and r2.status_code == 200

    prom_text = registry.render_prometheus()
    assert "# TYPE agent_suite_http_requests_total counter" in prom_text
    assert 'agent_suite_http_requests_total{method="GET",path="/a2a/tasks/:id",status="200"} 2' in (
        prom_text
    )
    assert "# TYPE agent_suite_http_request_duration_seconds histogram" in prom_text
    hist_count = (
        'agent_suite_http_request_duration_seconds_count{method="GET",path="/a2a/tasks/:id"} 2'
    )
    assert hist_count in prom_text
    assert "agent_suite_http_requests_in_flight 0" in prom_text
