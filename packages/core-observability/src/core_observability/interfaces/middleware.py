"""Pure ASGI middleware propagating W3C traceparent, correlation IDs, and HTTP metrics."""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core_observability.domain.context import (
    CORRELATION_HEADER,
    TRACE_HEADER,
    create_trace_context,
    current_trace_context,
    format_traceparent,
)
from core_observability.infrastructure.metrics import (
    MetricsRegistry,
    normalize_metric_path,
)


class ObservabilityMiddleware:
    """ASGI middleware binding per-request TraceContext, trace headers, and HTTP metrics."""

    def __init__(self, app: ASGIApp, *, metrics: MetricsRegistry | None = None) -> None:
        self.app = app
        self._metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        ctx = create_trace_context(
            traceparent=headers.get(TRACE_HEADER),
            correlation_id=headers.get(CORRELATION_HEADER),
            agent_id=headers.get("x-agent-id") or None,
        )
        token = current_trace_context.set(ctx)
        response_trace = format_traceparent(ctx).encode("latin-1")
        response_corr = ctx.correlation_id.encode("latin-1")

        path = str(scope.get("path", "/"))
        method = str(scope.get("method", "GET")).upper()
        record_metrics = self._metrics is not None and path != "/metrics"
        norm_path = normalize_metric_path(path) if record_metrics else path
        status_code = 500
        start_ts = time.perf_counter()

        if record_metrics and self._metrics is not None:
            self._metrics.inc_gauge("agent_suite_http_requests_in_flight")

        async def send_with_trace(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                msg_headers = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in msg_headers}
                if TRACE_HEADER.encode("latin-1") not in existing_keys:
                    msg_headers.append((TRACE_HEADER.encode("latin-1"), response_trace))
                if CORRELATION_HEADER.encode("latin-1") not in existing_keys:
                    msg_headers.append((CORRELATION_HEADER.encode("latin-1"), response_corr))
                message = {**message, "headers": msg_headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_trace)
        finally:
            if record_metrics and self._metrics is not None:
                elapsed = max(0.0, time.perf_counter() - start_ts)
                self._metrics.dec_gauge("agent_suite_http_requests_in_flight")
                self._metrics.inc_counter(
                    "agent_suite_http_requests_total",
                    {"method": method, "path": norm_path, "status": str(status_code)},
                )
                self._metrics.observe_histogram(
                    "agent_suite_http_request_duration_seconds",
                    elapsed,
                    {"method": method, "path": norm_path},
                )
            current_trace_context.reset(token)
