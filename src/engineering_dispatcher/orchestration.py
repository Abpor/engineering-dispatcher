"""Small local orchestration boundary; no service, scheduler, or unattended loop."""

from __future__ import annotations

import secrets
from typing import Any, Mapping

from .codex_build import CodexBuildAdapter, preparation_expectation
from .errors import AmbiguousExecutionError, ExecutorCommandError, ExecutorDisabledError, ValidationError
from .executor import ExecutionOutcome
from .policy import GitHistoryVerifier, RepositoryPolicy
from .registry import JobRegistry, SubmissionResult
from .schema import validate_request
from .state import ProviderStatus


class LocalExecutionBroker:
    """Explicit owner-driven submit/approve/execute operations for local qualification."""

    def __init__(
        self,
        registry: JobRegistry,
        policy: RepositoryPolicy,
        adapter: CodexBuildAdapter,
        *,
        history_verifier: GitHistoryVerifier,
        claimant: str = "local-dispatcher",
    ) -> None:
        self.registry = registry
        self.policy = policy
        self.adapter = adapter
        self.history_verifier = history_verifier
        self.claimant = claimant
        self._dispatch_session = secrets.token_hex(32)
        if adapter.authorization_gate is not None:
            raise ValidationError("adapter authorization gate is already bound")
        adapter.authorization_gate = lambda intent: registry.authorize_launch(
            intent, self._dispatch_session
        )

    def submit(self, raw_request: Mapping[str, Any]) -> SubmissionResult:
        return self.registry.submit(validate_request(raw_request, self.policy.repositories))

    def approve(self, job_id: str, request_hash: str, approved_by: str) -> None:
        """Trusted local owner operation; intentionally separate from submit and execute."""
        self.registry.approve(job_id, request_hash, approved_by, self.policy)

    def execute_approved(self, job_id: str) -> ExecutionOutcome:
        """Claim and execute exactly once; the caller must explicitly invoke this method."""
        if not self.adapter.config.enabled:
            raise ExecutorDisabledError("production executor remains disabled by default")
        claim = self.registry.claim(
            job_id, self.claimant, self.policy, self.history_verifier
        )
        binding = self.policy.binding(claim.request.repository)
        expectation = preparation_expectation(
            claim.request,
            claim.repository_path,
            claim.job_id,
            source_branch=binding.history_branch,
        )
        try:
            preparation = self.adapter.prepare(claim.request, claim.job_id, expectation)
            reserved = self.adapter.reserve_run(claim.attempt_id)
        except (ExecutorCommandError, ValidationError):
            outcome = ExecutionOutcome(ProviderStatus.FAILED)
            self.registry.record_outcome(job_id, claim.attempt_id, outcome)
            raise
        intent = self.registry.record_launch_intent(
            job_id,
            claim.attempt_id,
            preparation.worktree,
            reserved.run_id,
            reserved.output_dir,
            self._dispatch_session,
        )
        try:
            outcome = self.adapter.launch(claim.request, preparation, intent)
        except ExecutorCommandError:
            outcome = ExecutionOutcome(
                ProviderStatus.FAILED,
                run_id=reserved.run_id,
                worktree_ref=preparation.worktree,
            )
            self.registry.record_outcome(job_id, claim.attempt_id, outcome)
            raise
        except AmbiguousExecutionError:
            outcome = ExecutionOutcome(
                ProviderStatus.AMBIGUOUS_LAUNCH,
                run_id=reserved.run_id,
                worktree_ref=preparation.worktree,
            )
            self.registry.record_outcome(job_id, claim.attempt_id, outcome)
            raise
        self.registry.record_outcome(job_id, claim.attempt_id, outcome)
        return outcome
