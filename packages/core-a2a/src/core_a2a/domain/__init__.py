"""Pure domain models, exceptions, UUIDv7, and ports for agent-suite-core-a2a."""

from core_a2a.domain.exceptions import (
    A2AError,
    IdempotencyConflictError,
    IdempotencyRequiredError,
    InvalidStateTransitionError,
    TaskNotFoundError,
    UnknownSkillError,
)
from core_a2a.domain.models import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    AgentAuthentication,
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    InputRequired,
    TaskCancelRequest,
    TaskEnvelope,
    TaskInputSubmission,
    TaskRecord,
    TaskState,
    TaskTransition,
    envelope_fingerprint,
)
from core_a2a.domain.ports import TaskStore, TaskWebhookDispatcher
from core_a2a.domain.uuid7 import extract_uuid7_timestamp_ms, uuid7

__all__ = [
    "ALLOWED_TRANSITIONS",
    "A2AError",
    "AgentAuthentication",
    "AgentCapabilities",
    "AgentCard",
    "AgentSkill",
    "IdempotencyConflictError",
    "IdempotencyRequiredError",
    "InputRequired",
    "InvalidStateTransitionError",
    "TERMINAL_STATES",
    "TaskCancelRequest",
    "TaskEnvelope",
    "TaskInputSubmission",
    "TaskNotFoundError",
    "TaskRecord",
    "TaskState",
    "TaskStore",
    "TaskTransition",
    "TaskWebhookDispatcher",
    "UnknownSkillError",
    "envelope_fingerprint",
    "extract_uuid7_timestamp_ms",
    "uuid7",
]
