"""Documented lifecycle states and provider-status translation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from .errors import StateTransitionError


class JobState(str, Enum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    DISPATCHING = "dispatching"
    RUNNING = "running"
    AWAITING_VERIFICATION = "awaiting_verification"
    IN_REVIEW = "in_review"
    BLOCKED = "blocked"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    CANCELLED = "cancelled"


ALLOWED_TRANSITIONS: Mapping[JobState, frozenset[JobState]] = {
    JobState.PENDING_APPROVAL: frozenset({JobState.APPROVED, JobState.CANCELLED}),
    JobState.APPROVED: frozenset({JobState.DISPATCHING, JobState.CANCELLED}),
    JobState.DISPATCHING: frozenset(
        {
            JobState.RUNNING,
            JobState.AWAITING_VERIFICATION,
            JobState.BLOCKED,
            JobState.RECONCILIATION_REQUIRED,
            JobState.CANCELLED,
        }
    ),
    JobState.RUNNING: frozenset(
        {
            JobState.AWAITING_VERIFICATION,
            JobState.BLOCKED,
            JobState.RECONCILIATION_REQUIRED,
        }
    ),
    JobState.AWAITING_VERIFICATION: frozenset(
        {JobState.IN_REVIEW, JobState.BLOCKED, JobState.RECONCILIATION_REQUIRED}
    ),
    JobState.IN_REVIEW: frozenset(),
    JobState.BLOCKED: frozenset(),
    JobState.RECONCILIATION_REQUIRED: frozenset(
        {
            JobState.RUNNING,
            JobState.AWAITING_VERIFICATION,
            JobState.BLOCKED,
            JobState.CANCELLED,
        }
    ),
    JobState.CANCELLED: frozenset(),
}


def require_transition(current: JobState, target: JobState) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise StateTransitionError(f"transition {current.value} -> {target.value} is not allowed")


class ProviderStatus(str, Enum):
    RUNNING = "running"
    COMPLETE = "complete"
    USAGE_LIMIT = "usage_limit"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    AMBIGUOUS_LAUNCH = "ambiguous_launch"


class AttemptPhase(str, Enum):
    LAUNCH_NOT_ATTEMPTED = "launch_not_attempted"
    LAUNCH_IN_PROGRESS = "launch_in_progress"
    KNOWN_ACTIVE_RUN = "known_active_run"
    CONFIRMED_TERMINAL_RUN = "confirmed_terminal_run"
    UNKNOWN_AMBIGUOUS = "unknown_ambiguous"


class FailureClassification(str, Enum):
    PROVIDER_USAGE_LIMIT = "provider_usage_limit"
    EXECUTION_TIMEOUT = "execution_timeout"
    EXECUTION_INTERRUPTED = "execution_interrupted"
    EXECUTOR_FAILED = "executor_failed"
    AMBIGUOUS_LAUNCH = "ambiguous_launch"
    VERIFICATION_FAILED = "verification_failed"
    CANCELLED_BEFORE_START = "cancelled_before_start"
    CANCELLATION_TERMINATION_UNVERIFIED = "cancellation_termination_unverified"


@dataclass(frozen=True, slots=True)
class StatusTranslation:
    state: JobState
    failure_classification: FailureClassification | None
    verification_status: str


def translate_provider_status(status: ProviderStatus) -> StatusTranslation:
    """Translate known harness outcomes without provider fallback or acceptance."""
    translations = {
        ProviderStatus.RUNNING: StatusTranslation(JobState.RUNNING, None, "not_started"),
        ProviderStatus.COMPLETE: StatusTranslation(
            JobState.AWAITING_VERIFICATION, None, "pending"
        ),
        ProviderStatus.USAGE_LIMIT: StatusTranslation(
            JobState.BLOCKED, FailureClassification.PROVIDER_USAGE_LIMIT, "not_started"
        ),
        ProviderStatus.TIMEOUT: StatusTranslation(
            JobState.BLOCKED, FailureClassification.EXECUTION_TIMEOUT, "not_started"
        ),
        ProviderStatus.INTERRUPTED: StatusTranslation(
            JobState.BLOCKED, FailureClassification.EXECUTION_INTERRUPTED, "not_started"
        ),
        ProviderStatus.FAILED: StatusTranslation(
            JobState.BLOCKED, FailureClassification.EXECUTOR_FAILED, "not_started"
        ),
        ProviderStatus.AMBIGUOUS_LAUNCH: StatusTranslation(
            JobState.RECONCILIATION_REQUIRED, FailureClassification.AMBIGUOUS_LAUNCH, "not_started"
        ),
    }
    return translations[status]
