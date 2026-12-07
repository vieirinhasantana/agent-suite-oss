"""Async A2A push notification / webhook dispatcher with outbound URL validation."""

from __future__ import annotations

import ipaddress
import logging
from urllib.parse import urlparse

import httpx

from core_a2a.domain.models import TaskRecord

logger = logging.getLogger(__name__)


def _validate_webhook_url(url: str, *, allow_private_hosts: bool) -> None:
    """Validate webhook URL scheme and guard against loopback/link-local/private IP SSRF."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported webhook URL: {url!r}")

    if allow_private_hosts:
        return

    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"Private webhook host is not allowed: {host!r}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ValueError(f"Private/reserved webhook IP is not allowed: {host!r}")


class WebhookDispatcher:
    """Delivers A2A task state updates to a task's webhook_url."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 5.0,
        allow_private_hosts: bool | None = None,
    ) -> None:
        self._external_client = client
        self._transport = transport
        self._timeout = timeout
        self._allow_private_hosts = (
            allow_private_hosts
            if allow_private_hosts is not None
            else (client is not None or transport is not None)
        )

    async def dispatch(self, task: TaskRecord) -> bool:
        """POST the serialized TaskRecord to task.webhook_url, returning delivery success."""
        if not task.webhook_url:
            return False

        try:
            _validate_webhook_url(
                task.webhook_url, allow_private_hosts=self._allow_private_hosts
            )
        except ValueError as exc:
            logger.warning("Blocked unsafe webhook URL %s: %s", task.webhook_url, exc)
            return False

        payload = task.model_dump(mode="json")
        try:
            if self._external_client is not None:
                response = await self._external_client.post(task.webhook_url, json=payload)
            else:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    timeout=self._timeout,
                ) as client:
                    response = await client.post(task.webhook_url, json=payload)
            return response.is_success
        except httpx.HTTPError as exc:
            logger.warning("Webhook delivery to %s failed: %s", task.webhook_url, exc)
            return False
