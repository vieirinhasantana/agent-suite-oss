"""HTTP/FastAPI delivery interfaces for agent-suite-core-a2a."""

from core_a2a.interfaces.router import build_a2a_router
from core_a2a.interfaces.server import A2AServer

__all__ = ["A2AServer", "build_a2a_router"]
