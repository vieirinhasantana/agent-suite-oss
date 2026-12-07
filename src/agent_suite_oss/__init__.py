"""Unified Open Core platform libraries for AI agents (MCP, A2A, AP2, Auth, Ledger, x402)."""

from __future__ import annotations

import core_a2a
import core_ap2
import core_auth
import core_ledger
import core_mcp
import core_x402

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "core_a2a",
    "core_ap2",
    "core_auth",
    "core_ledger",
    "core_mcp",
    "core_x402",
]
