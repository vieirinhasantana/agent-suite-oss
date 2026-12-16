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


class DuplicateIntentWindowError(LedgerError):
    """Raised when a duplicate spend intent arrives with a new key inside the loop guard window."""

    code: str = "DUPLICATE_INTENT_WINDOW"
