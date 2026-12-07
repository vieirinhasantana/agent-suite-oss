"""A2A Server facade wiring infrastructure defaults and FastAPI router."""

from __future__ import annotations

from fastapi import APIRouter

from core_a2a.application.engine import A2ATaskEngine
from core_a2a.domain.models import AgentCapabilities
from core_a2a.domain.ports import (
    A2ATokenVerifier,
    AsyncTaskStore,
    TaskStore,
    TaskWebhookDispatcher,
)
from core_a2a.infrastructure.memory_store import InMemoryTaskStore
from core_a2a.infrastructure.webhooks import WebhookDispatcher
from core_a2a.interfaces.router import build_a2a_router


class A2AServer(A2ATaskEngine):
    """High-level A2A server wiring default local store/webhook adapters and FastAPI routes."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        url: str,
        version: str = "0.1.0",
        auth_schemes: list[str] | None = None,
        capabilities: AgentCapabilities | None = None,
        trust_attestation: str | None = None,
        store: TaskStore | AsyncTaskStore | None = None,
        webhook_dispatcher: TaskWebhookDispatcher | None = None,
        auth_verifier: A2ATokenVerifier | None = None,
        require_auth: bool = False,
    ) -> None:
        super().__init__(
            name=name,
            description=description,
            url=url,
            version=version,
            auth_schemes=auth_schemes,
            capabilities=capabilities,
            trust_attestation=trust_attestation,
            store=store or InMemoryTaskStore(),
            webhook_dispatcher=webhook_dispatcher or WebhookDispatcher(),
        )
        self.auth_verifier = auth_verifier
        self.require_auth = require_auth

    def create_router(self) -> APIRouter:
        """Build a FastAPI APIRouter exposing Agent Card, task endpoints, and SSE events."""
        return build_a2a_router(
            self,
            auth_verifier=self.auth_verifier,
            require_auth=self.require_auth,
        )
