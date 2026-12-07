"""Optional zero-hard-dependency OpenTelemetry span bridge."""

from __future__ import annotations

import importlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from core_observability.domain.context import TraceContext, bind_trace_context


@contextmanager
def start_span(
    name: str,
    *,
    attributes: Mapping[str, Any] | None = None,
    tracer_name: str = "agent_suite",
    agent_id: str | None = None,
    task_id: str | None = None,
) -> Iterator[TraceContext]:
    """Create a child TraceContext span and mirror it to OpenTelemetry if installed."""
    otel_span_cm: Any | None = None
    try:
        otel_trace = importlib.import_module("opentelemetry.trace")
        tracer = otel_trace.get_tracer(tracer_name)
        otel_span_cm = tracer.start_as_current_span(name, attributes=dict(attributes or {}))
    except Exception:
        otel_span_cm = None

    with bind_trace_context(agent_id=agent_id, task_id=task_id) as ctx:
        if otel_span_cm is None:
            yield ctx
            return
        with otel_span_cm as span:
            if hasattr(span, "set_attribute"):
                span.set_attribute("agent_suite.trace_id", ctx.trace_id)
                span.set_attribute("agent_suite.correlation_id", ctx.correlation_id)
                if ctx.agent_id is not None:
                    span.set_attribute("agent_suite.agent_id", ctx.agent_id)
                if ctx.task_id is not None:
                    span.set_attribute("agent_suite.task_id", ctx.task_id)
            yield ctx
