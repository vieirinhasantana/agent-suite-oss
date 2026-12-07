"""Domain exceptions for A2A protocol operations."""

from __future__ import annotations


class A2AError(Exception):
    """Base error for A2A protocol operations."""


class TaskNotFoundError(A2AError):
    """Raised when a task_id does not exist in the task store."""


class InvalidStateTransitionError(A2AError):
    """Raised when attempting an invalid task lifecycle transition."""


class UnknownSkillError(A2AError):
    """Raised when a caller requests an unregistered A2A skill."""


class IdempotencyRequiredError(A2AError):
    """Raised when a skill requiring idempotency_key is called without one."""


class IdempotencyConflictError(A2AError):
    """Raised when an idempotency_key is reused with different parameters."""
