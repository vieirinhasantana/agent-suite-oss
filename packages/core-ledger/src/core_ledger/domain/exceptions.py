"""Domain exceptions for agent-suite-core-ledger."""

from __future__ import annotations


class LedgerError(Exception):
    """Base error for ledger operations."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency_key is reused with different parameters."""


class InsufficientBudgetError(LedgerError):
    """Raised when a reservation or transaction exceeds available budget."""


class ReservationNotFoundError(LedgerError):
    """Raised when a reservation ID does not exist."""


class InvalidReservationStateError(LedgerError):
    """Raised when a reservation cannot transition from its current state."""
