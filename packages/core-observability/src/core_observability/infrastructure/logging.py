"""Structured JSON logging with automatic TraceContext enrichment."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import IO, Any

from core_observability.domain.context import get_trace_context


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON including active trace context."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx = get_trace_context()
        if ctx is not None:
            payload["trace_id"] = ctx.trace_id
            payload["span_id"] = ctx.span_id
            payload["correlation_id"] = ctx.correlation_id
            if ctx.parent_span_id is not None:
                payload["parent_span_id"] = ctx.parent_span_id
            if ctx.agent_id is not None:
                payload["agent_id"] = ctx.agent_id
            if ctx.task_id is not None:
                payload["task_id"] = ctx.task_id

        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)

        return json.dumps(payload, separators=(",", ":"), default=str)


def configure_structured_logging(
    *,
    logger_name: str = "agent_suite",
    level: int = logging.INFO,
    stream: IO[str] | None = None,
) -> logging.Logger:
    """Configure a logger to emit structured JSON lines with trace context."""
    target = logging.getLogger(logger_name)
    target.setLevel(level)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    target.handlers.clear()
    target.addHandler(handler)
    target.propagate = False
    return target
