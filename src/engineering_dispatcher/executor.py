"""Narrow executor protocol and offline-only deterministic implementation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .planning import CommandPlan
from .state import ProviderStatus


class RetryReason(str, Enum):
    PROVIDER_USAGE_LIMIT = "provider_usage_limit"
    HARNESS_BACKOFF = "harness_backoff"


@dataclass(frozen=True, slots=True)
class RetryMetadata:
    retryable: bool
    retry_after_seconds: int | None = None
    reason: RetryReason | None = None


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    status: ProviderStatus
    run_id: str | None = None
    worktree_ref: str | None = None
    retry: RetryMetadata | None = None
    candidate_evidence_id: str | None = None
    retry_after_at: str | None = None


@dataclass(frozen=True, slots=True)
class LaunchIntent:
    job_id: str
    attempt_id: str
    intent_id: str
    worktree_ref: str
    run_id: str | None = None
    output_dir: str | None = None
    dispatch_session: str | None = None


class Executor(Protocol):
    identifier: str

    def execute(self, plan: CommandPlan) -> ExecutionOutcome:
        """Accept a prevalidated plan and return a bounded outcome."""


class SimulatedExecutor:
    """Returns configured outcomes; performs no I/O, network, model, or subprocess work."""

    identifier = "codex-build"

    def __init__(self, outcomes: tuple[ExecutionOutcome, ...]) -> None:
        if not outcomes:
            raise ValueError("at least one simulated outcome is required")
        self._outcomes = outcomes
        self._position = 0
        self.seen_plans: list[CommandPlan] = []

    def execute(self, plan: CommandPlan) -> ExecutionOutcome:
        self.seen_plans.append(plan)
        position = min(self._position, len(self._outcomes) - 1)
        outcome = self._outcomes[position]
        self._position += 1
        return outcome
