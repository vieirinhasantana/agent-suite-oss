"""Domain exceptions for agent-suite-core-auth."""

from __future__ import annotations


class AuthVerificationError(Exception):
    """Raised when a JWT, AP2 mandate, or trust attestation fails verification."""
