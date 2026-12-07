"""Domain exceptions for x402 payment operations."""

from __future__ import annotations


class X402Error(Exception):
    """Base error for x402 payment operations."""


class X402PolicyDeniedError(X402Error):
    """Raised when a payment requirement violates a local policy hook."""


class X402PaymentFailedError(X402Error):
    """Raised when settling or parsing an x402 payment fails."""
