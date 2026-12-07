"""Async A2A webhook dispatcher with anti-DNS-rebinding SSRF checks, signatures & retries."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import socket
import time
from collections.abc import Awaitable, Callable, Mapping
from types import TracebackType
from urllib.parse import urlparse

import httpx
from core_auth import (
    MLDSA_ALGORITHM,
    AuthVerificationError,
    KeyResolverInput,
    KeyRing,
    MLDSAKeyPair,
    load_public_key,
)
from core_observability import trace_headers
from cryptography.exceptions import InvalidSignature

from core_a2a.domain.models import TaskRecord

logger = logging.getLogger(__name__)

DNSResolver = Callable[[str], list[str]]


def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _validate_webhook_url(
    url: str,
    *,
    allow_private_hosts: bool,
    dns_resolver: DNSResolver | None = None,
) -> None:
    """Validate URL scheme and reject literal or DNS-resolved private/loopback IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported webhook URL: {url!r}")

    if allow_private_hosts:
        return

    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"Private webhook host is not allowed: {host!r}")

    try:
        ipaddress.ip_address(host)
        resolved = [host]
    except ValueError:
        resolver = dns_resolver or _default_dns_resolver
        try:
            resolved = resolver(host)
        except OSError as exc:
            raise ValueError(f"Webhook DNS resolution failed for {host!r}: {exc}") from exc

    for candidate_ip in resolved:
        if _is_forbidden_ip(candidate_ip):
            raise ValueError(f"Private/reserved webhook IP {candidate_ip!r} is not allowed")


def _sign_webhook_headers(
    body_bytes: bytes,
    *,
    signing_key: MLDSAKeyPair | None,
    hmac_secret: str | bytes | None,
    timestamp: int,
) -> dict[str, str]:
    headers: dict[str, str] = {"X-A2A-Timestamp": str(timestamp)}
    signed_input = f"{timestamp}.".encode("ascii") + body_bytes

    if signing_key is not None:
        sig = signing_key.private_key.sign(signed_input)
        headers["X-A2A-Signature-Alg"] = MLDSA_ALGORITHM
        headers["X-A2A-Signature-Kid"] = signing_key.key_id
        headers["X-A2A-Signature"] = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")

    if hmac_secret is not None:
        secret_bytes = (
            hmac_secret.encode("utf-8") if isinstance(hmac_secret, str) else hmac_secret
        )
        digest = hmac.new(secret_bytes, signed_input, hashlib.sha256).hexdigest()
        headers["X-A2A-Signature-256"] = f"sha256={digest}"

    return headers


def verify_webhook_signature(
    body: bytes,
    headers: Mapping[str, str],
    *,
    public_key: KeyResolverInput | None = None,
    hmac_secret: str | bytes | None = None,
    max_age_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify ML-DSA-65 and/or HMAC-SHA256 webhook signature headers."""
    normalized = {k.lower(): v for k, v in headers.items()}
    raw_ts = normalized.get("x-a2a-timestamp")
    if not raw_ts:
        return False
    try:
        ts = int(raw_ts)
    except ValueError:
        return False

    current = int(time.time()) if now_ts is None else now_ts
    if abs(current - ts) > max_age_seconds:
        return False

    signed_input = f"{ts}.".encode("ascii") + body
    if public_key is not None and not _verify_mldsa_webhook(signed_input, normalized, public_key):
        return False

    if hmac_secret is not None and not _verify_hmac_webhook(signed_input, normalized, hmac_secret):
        return False

    return public_key is not None or hmac_secret is not None


def _verify_mldsa_webhook(
    signed_input: bytes, normalized_headers: Mapping[str, str], public_key: KeyResolverInput
) -> bool:
    sig_b64 = normalized_headers.get("x-a2a-signature")
    if not sig_b64 or normalized_headers.get("x-a2a-signature-alg") != MLDSA_ALGORITHM:
        return False
    padded = sig_b64 + ("=" * (-len(sig_b64) % 4))
    try:
        signature = base64.urlsafe_b64decode(padded.encode("ascii"))
        if isinstance(public_key, KeyRing):
            kid = normalized_headers.get("x-a2a-signature-kid", "")
            pub = public_key.resolve(kid)
        else:
            pub = load_public_key(public_key)
        pub.verify(signature, signed_input)
        return True
    except (AuthVerificationError, InvalidSignature, ValueError, TypeError):
        return False


def _verify_hmac_webhook(
    signed_input: bytes, normalized_headers: Mapping[str, str], hmac_secret: str | bytes
) -> bool:
    header_sig = normalized_headers.get("x-a2a-signature-256", "")
    if not header_sig.startswith("sha256="):
        return False
    secret_bytes = hmac_secret.encode("utf-8") if isinstance(hmac_secret, str) else hmac_secret
    expected = f"sha256={hmac.new(secret_bytes, signed_input, hashlib.sha256).hexdigest()}"
    return hmac.compare_digest(header_sig, expected)


class WebhookDispatcher:
    """Delivers A2A task state updates with SSRF checks, signatures, and retries."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 5.0,
        allow_private_hosts: bool | None = None,
        dns_resolver: DNSResolver | None = None,
        signing_key: MLDSAKeyPair | None = None,
        hmac_secret: str | bytes | None = None,
        max_retries: int = 2,
        backoff_base_seconds: float = 0.1,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._external_client = client
        self._transport = transport
        self._timeout = timeout
        self._allow_private_hosts = (
            allow_private_hosts
            if allow_private_hosts is not None
            else (client is not None or transport is not None)
        )
        self._dns_resolver = dns_resolver
        self._signing_key = signing_key
        self._hmac_secret = hmac_secret
        self._max_retries = max(0, max_retries)
        self._backoff_base = backoff_base_seconds
        self._sleep = sleep
        self._pooled_client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> WebhookDispatcher:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        loop = asyncio.get_running_loop()
        if (
            self._pooled_client is None
            or self._pooled_client.is_closed
            or self._client_loop is not loop
        ):
            self._pooled_client = httpx.AsyncClient(
                transport=self._transport, timeout=self._timeout
            )
            self._client_loop = loop
        return self._pooled_client

    async def aclose(self) -> None:
        """Close the internally managed pooled AsyncClient if open."""
        if self._pooled_client is not None and not self._pooled_client.is_closed:
            await self._pooled_client.aclose()
        self._pooled_client = None
        self._client_loop = None

    async def _post_once(
        self, url: str, body_bytes: bytes, headers: dict[str, str]
    ) -> httpx.Response:
        client = self._get_client()
        return await client.post(url, content=body_bytes, headers=headers)

    async def dispatch(self, task: TaskRecord) -> bool:
        """POST serialized TaskRecord to task.webhook_url with retries and optional signatures."""
        if not task.webhook_url:
            return False

        try:
            await asyncio.to_thread(
                _validate_webhook_url,
                task.webhook_url,
                allow_private_hosts=self._allow_private_hosts,
                dns_resolver=self._dns_resolver,
            )
        except ValueError as exc:
            logger.warning("Blocked unsafe webhook URL %s: %s", task.webhook_url, exc)
            return False

        body_bytes = task.model_dump_json().encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json", **trace_headers()}
        if self._signing_key is not None or self._hmac_secret is not None:
            sig_headers = await asyncio.to_thread(
                _sign_webhook_headers,
                body_bytes,
                signing_key=self._signing_key,
                hmac_secret=self._hmac_secret,
                timestamp=int(time.time()),
            )
            headers.update(sig_headers)

        for attempt in range(self._max_retries + 1):
            try:
                response = await self._post_once(task.webhook_url, body_bytes, headers)
                if response.is_success:
                    return True
                if response.status_code not in (429, 500, 502, 503, 504):
                    return False
            except httpx.HTTPError as exc:
                logger.warning(
                    "Webhook attempt %d to %s failed: %s", attempt + 1, task.webhook_url, exc
                )

            if attempt < self._max_retries:
                await self._sleep(self._backoff_base * (2**attempt))

        return False
