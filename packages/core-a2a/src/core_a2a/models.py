"""Pydantic models, task lifecycle states, and exceptions for core-a2a."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core_a2a.uuid7 import uuid7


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


class AgentCapabilities(BaseModel):
    """A2A Agent Card capability flags."""

    model_config = ConfigDict(populate_by_name=True)

    streaming: bool = True
    push_notifications: bool = Field(default=True, alias="pushNotifications")
    state_transition_history: bool = Field(default=True, alias="stateTransitionHistory")


class AgentAuthentication(BaseModel):
    """A2A Agent Card authentication schemes."""

    schemes: list[str] = Field(default_factory=lambda: ["bearer"])


class AgentSkill(BaseModel):
    """Skill entry published inside an Agent Card."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    name: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict, alias="inputSchema")
    output_schema: dict[str, Any] = Field(default_factory=dict, alias="outputSchema")


class AgentCard(BaseModel):
    """Standard A2A Agent Card served at /.well-known/agent-card.json."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    description: str
    url: str
    version: str = "1.0.0"
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)
    authentication: AgentAuthentication = Field(default_factory=AgentAuthentication)
    default_input_modes: list[str] = Field(
        default_factory=lambda: ["application/json", "text/plain"],
        alias="defaultInputModes",
    )
    default_output_modes: list[str] = Field(
        default_factory=lambda: ["application/json"],
        alias="defaultOutputModes",
    )
    skills: list[AgentSkill] = Field(default_factory=list)
    trust_attestation: str | None = None


class TaskState(StrEnum):
    """Standard A2A task states."""

    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED}
)

ALLOWED_TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState.SUBMITTED: {TaskState.WORKING, TaskState.CANCELED, TaskState.FAILED},
    TaskState.WORKING: {
        TaskState.INPUT_REQUIRED,
        TaskState.COMPLETED,
        TaskState.FAILED,
        TaskState.CANCELED,
    },
    TaskState.INPUT_REQUIRED: {
        TaskState.WORKING,
        TaskState.COMPLETED,
        TaskState.FAILED,
        TaskState.CANCELED,
    },
    TaskState.COMPLETED: set(),
    TaskState.FAILED: set(),
    TaskState.CANCELED: set(),
}


class TaskEnvelope(BaseModel):
    """Standard A2A task request envelope."""

    task_id: str = Field(default_factory=uuid7)
    context_id: str = Field(default_factory=uuid7)
    caller_agent_id: str = Field(min_length=1)
    skill_id: str = Field(min_length=1)
    input: dict[str, Any] = Field(default_factory=dict)
    max_budget: str | None = None
    trust_attestation: str | None = None
    idempotency_key: str | None = None
    webhook_url: str | None = None


class TaskTransition(BaseModel):
    """Audit record of a single task state transition."""

    from_state: TaskState | None
    to_state: TaskState
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    reason: str | None = None


class TaskRecord(BaseModel):
    """Persisted A2A task record with transition history and output/error."""

    task_id: str
    context_id: str
    caller_agent_id: str
    skill_id: str
    state: TaskState
    input: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] | None = None
    error: str | None = None
    prompt: str | None = None
    max_budget: str | None = None
    trust_attestation: str | None = None
    idempotency_key: str | None = None
    webhook_url: str | None = None
    history: list[TaskTransition] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class InputRequired(BaseModel):
    """Returned by a skill handler when human or caller input is needed."""

    prompt: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class TaskInputSubmission(BaseModel):
    """Request body for POST /a2a/tasks/{task_id}/input."""

    input: dict[str, Any] = Field(default_factory=dict)


class TaskCancelRequest(BaseModel):
    """Optional request body for POST /a2a/tasks/{task_id}/cancel."""

    reason: str | None = None
