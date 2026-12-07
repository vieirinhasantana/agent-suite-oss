"""agent-suite-core-observability public API."""

from core_observability.domain.context import (
    CORRELATION_HEADER,
    TRACE_HEADER,
    TraceContext,
    bind_trace_context,
    create_trace_context,
    current_trace_context,
    format_traceparent,
    generate_correlation_id,
    generate_span_id,
    generate_trace_id,
    get_trace_context,
    parse_traceparent,
    trace_headers,
)
from core_observability.infrastructure.logging import (
    JsonLogFormatter,
    configure_structured_logging,
)
from core_observability.infrastructure.metrics import (
    MetricsRegistry,
    normalize_metric_path,
)
from core_observability.infrastructure.otel import start_span
from core_observability.interfaces.middleware import ObservabilityMiddleware

__all__ = [
    "CORRELATION_HEADER",
    "JsonLogFormatter",
    "MetricsRegistry",
    "ObservabilityMiddleware",
    "TRACE_HEADER",
    "TraceContext",
    "bind_trace_context",
    "configure_structured_logging",
    "create_trace_context",
    "current_trace_context",
    "format_traceparent",
    "generate_correlation_id",
    "generate_span_id",
    "generate_trace_id",
    "get_trace_context",
    "normalize_metric_path",
    "parse_traceparent",
    "start_span",
    "trace_headers",
]
