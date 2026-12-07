"""Pure W3C traceparent and correlation context domain rules."""

from __future__ import annotations

import re
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace

TRACE_HEADER = "traceparent"
CORRELATION_HEADER = "x-correlation-id"

_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def generate_trace_id() -> str:
    """Return a non-zero 32-hex-character W3C trace ID."""
    return secrets.token_hex(16)


def generate_span_id() -> str:
    """Return a non-zero 16-hex-character W3C span ID."""
    return secrets.token_hex(8)


def generate_correlation_id() -> str:
    """Return a UUID4 correlation identifier."""
    return str(uuid.uuid4())


@dataclass(frozen=True, slots=True)
class TraceContext:
    """Active request correlation and W3C Trace Context values."""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    sampled: bool = True
    correlation_id: str = ""
    agent_id: str | None = None
    task_id: str | None = None

    def __post_init__(self) -> None:
        if not self.correlation_id:
            object.__setattr__(self, "correlation_id", self.trace_id)

    def child_span(
        self,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> TraceContext:
        """Create a child TraceContext preserving trace_id and correlation_id."""
        return replace(
            self,
            parent_span_id=self.span_id,
            span_id=generate_span_id(),
            agent_id=agent_id if agent_id is not None else self.agent_id,
            task_id=task_id if task_id is not None else self.task_id,
        )


def parse_traceparent(header: str) -> tuple[str, str, bool] | None:
    """Parse a W3C traceparent header into (trace_id, parent_span_id, sampled)."""
    cleaned = header.strip().lower()
    match = _TRACEPARENT_RE.match(cleaned)
    if match is None:
        return None
    version, trace_id, span_id, flags = match.groups()
    if version == "ff" or trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    sampled = (int(flags, 16) & 0x01) == 1
    return trace_id, span_id, sampled


def format_traceparent(ctx: TraceContext) -> str:
    """Format a TraceContext as a W3C traceparent header string."""
    flags = "01" if ctx.sampled else "00"
    return f"00-{ctx.trace_id}-{ctx.span_id}-{flags}"


current_trace_context: ContextVar[TraceContext | None] = ContextVar(
    "agent_suite_trace_context", default=None
)


def get_trace_context() -> TraceContext | None:
    """Return the active TraceContext for the current execution context."""
    return current_trace_context.get()


def create_trace_context(
    *,
    traceparent: str | None = None,
    correlation_id: str | None = None,
    agent_id: str | None = None,
    task_id: str | None = None,
) -> TraceContext:
    """Create a TraceContext from optional incoming traceparent and correlation headers."""
    parsed = parse_traceparent(traceparent) if traceparent else None
    if parsed is not None:
        trace_id, parent_span_id, sampled = parsed
    else:
        trace_id = generate_trace_id()
        parent_span_id = None
        sampled = True
    return TraceContext(
        trace_id=trace_id,
        span_id=generate_span_id(),
        parent_span_id=parent_span_id,
        sampled=sampled,
        correlation_id=correlation_id or trace_id,
        agent_id=agent_id,
        task_id=task_id,
    )


@contextmanager
def bind_trace_context(
    *,
    ctx: TraceContext | None = None,
    traceparent: str | None = None,
    correlation_id: str | None = None,
    agent_id: str | None = None,
    task_id: str | None = None,
) -> Iterator[TraceContext]:
    """Bind a new or updated TraceContext for the duration of a with-block."""
    active = ctx
    if active is None:
        existing = current_trace_context.get()
        if existing is not None and traceparent is None:
            active = existing.child_span(agent_id=agent_id, task_id=task_id)
            if correlation_id is not None:
                active = replace(active, correlation_id=correlation_id)
        else:
            active = create_trace_context(
                traceparent=traceparent,
                correlation_id=correlation_id,
                agent_id=agent_id,
                task_id=task_id,
            )
    token = current_trace_context.set(active)
    try:
        yield active
    finally:
        current_trace_context.reset(token)


def trace_headers(ctx: TraceContext | None = None) -> dict[str, str]:
    """Build outbound propagation headers from the provided or active TraceContext."""
    active = ctx if ctx is not None else current_trace_context.get()
    if active is None:
        return {}
    return {
        TRACE_HEADER: format_traceparent(active),
        CORRELATION_HEADER: active.correlation_id,
    }
