"""Production edge-hardening ASGI middlewares (rate limit, max body size, security headers)."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence

from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _extract_client_key(headers: dict[str, str], scope: Scope) -> str:
    cred = ""
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        cred = auth[7:].strip()
    elif headers.get("x-api-key"):
        cred = headers["x-api-key"].strip()
    if cred:
        digest = hashlib.sha256(cred.encode("utf-8")).hexdigest()[:16]
        return f"key:{digest}"

    xff = headers.get("x-forwarded-for", "")
    if xff:
        first = xff.split(",", 1)[0].strip()
        if first:
            return f"ip:{first}"

    client = scope.get("client")
    if isinstance(client, tuple | list) and client:
        return f"ip:{client[0]}"
    return "ip:unknown"


async def _send_json_response(
    send: Send,
    *,
    status: int,
    payload: dict[str, str],
    extra_headers: Sequence[tuple[bytes, bytes]] = (),
) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        *extra_headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class RateLimitMiddleware:
    """Pure ASGI in-memory token-bucket rate limiter per API key or client IP."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        requests_per_minute: int = 120,
        burst: int | None = None,
        exempt_paths: Sequence[str] = ("/health", "/ready", "/metrics"),
        max_buckets: int = 10_000,
    ) -> None:
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be >= 1")
        self.app = app
        self._rpm = requests_per_minute
        self._rate_per_sec = requests_per_minute / 60.0
        self._capacity = float(burst if burst is not None and burst >= 1 else requests_per_minute)
        self._exempt_paths = tuple(exempt_paths)
        self._max_buckets = max(1, max_buckets)
        self._buckets: dict[str, tuple[float, float]] = {}

    def _consume(self, client_key: str) -> tuple[bool, int, int]:
        now = time.monotonic()
        tokens, last_ts = self._buckets.get(client_key, (self._capacity, now))
        elapsed = max(0.0, now - last_ts)
        tokens = min(self._capacity, tokens + elapsed * self._rate_per_sec)

        if client_key not in self._buckets and len(self._buckets) >= self._max_buckets:
            oldest_key = next(iter(self._buckets))
            del self._buckets[oldest_key]

        if tokens < 1.0:
            self._buckets[client_key] = (tokens, now)
            retry_after = max(1, int((1.0 - tokens) / self._rate_per_sec) + 1)
            return False, 0, retry_after

        remaining = tokens - 1.0
        self._buckets[client_key] = (remaining, now)
        return True, int(remaining), 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if path in self._exempt_paths:
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        allowed, remaining, retry_after = self._consume(_extract_client_key(headers, scope))
        limit_hdr = str(self._rpm).encode("ascii")

        if not allowed:
            await _send_json_response(
                send,
                status=429,
                payload={"error": "rate_limit_exceeded", "detail": "Too many requests"},
                extra_headers=(
                    (b"retry-after", str(retry_after).encode("ascii")),
                    (b"x-ratelimit-limit", limit_hdr),
                    (b"x-ratelimit-remaining", b"0"),
                ),
            )
            return

        rem_hdr = str(remaining).encode("ascii")

        async def send_with_rate_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                msg_headers = list(message.get("headers", []))
                msg_headers.append((b"x-ratelimit-limit", limit_hdr))
                msg_headers.append((b"x-ratelimit-remaining", rem_hdr))
                message = {**message, "headers": msg_headers}
            await send(message)

        await self.app(scope, receive, send_with_rate_headers)


class _BodyTooLargeError(Exception):
    """Internal control-flow signal raised when streamed body exceeds limit."""


def _content_length_exceeded(scope: Scope, max_bytes: int) -> bool:
    for raw_key, raw_val in scope.get("headers", []):
        if raw_key.lower() == b"content-length":
            try:
                return int(raw_val.decode("ascii").strip()) > max_bytes
            except ValueError:
                return False
    return False


class MaxBodySizeMiddleware:
    """Pure ASGI middleware rejecting requests whose body exceeds max_body_bytes."""

    def __init__(self, app: ASGIApp, *, max_body_bytes: int = 1_048_576) -> None:
        if max_body_bytes < 1:
            raise ValueError("max_body_bytes must be >= 1")
        self.app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if _content_length_exceeded(scope, self._max_body_bytes):
            await _send_json_response(
                send,
                status=413,
                payload={
                    "error": "payload_too_large",
                    "detail": f"Request body exceeds limit of {self._max_body_bytes} bytes",
                },
            )
            return

        received = 0
        response_started = False

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def guarded_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_body_bytes:
                    raise _BodyTooLargeError()
            return message

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _BodyTooLargeError:
            if not response_started:
                await _send_json_response(
                    send,
                    status=413,
                    payload={
                        "error": "payload_too_large",
                        "detail": f"Request body exceeds limit of {self._max_body_bytes} bytes",
                    },
                )


class SecurityHeadersMiddleware:
    """Pure ASGI middleware injecting baseline HTTP security response headers."""

    _DEFAULT_HEADERS: tuple[tuple[bytes, bytes], ...] = (
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"cache-control", b"no-store"),
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_security(message: Message) -> None:
            if message["type"] == "http.response.start":
                msg_headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in msg_headers}
                for key, val in self._DEFAULT_HEADERS:
                    if key not in existing:
                        msg_headers.append((key, val))
                message = {**message, "headers": msg_headers}
            await send(message)

        await self.app(scope, receive, send_with_security)
