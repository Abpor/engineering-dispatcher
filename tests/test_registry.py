from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from engineering_dispatcher.errors import (
    ApprovalError,
    ClaimError,
    ConflictError,
    StateTransitionError,
    ValidationError,
)
from engineering_dispatcher.executor import ExecutionOutcome
from engineering_dispatcher.policy import RepositoryPolicy
from engineering_dispatcher.registry import JobRegistry, VerificationEvidence
from engineering_dispatcher.results import bounded_audit
from engineering_dispatcher.schema import validate_request
from engineering_dispatcher.state import JobState, ProviderStatus, require_transition

from test_schema import ALLOWED, valid_raw


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "jobs.sqlite3"
        self.registry = JobRegistry(self.database)
        self.request = validate_request(valid_raw(), ALLOWED)
        self.policy = RepositoryPolicy.create(ALLOWED)

    def submit(self):
        return self.registry.submit(self.request)

    def approved_claim(self):
        submission = self.submit()
        self.registry.approve(
            submission.job_id, self.request.request_hash, "local-owner", self.policy
        )
        claim = self.registry.claim(submission.job_id, "worker-1", self.policy, lambda *args: True)
        self.registry.record_launch_intent(
            submission.job_id, claim.attempt_id, "/srv/broker/worktrees/prepared"
        )
        return submission, claim

    def test_duplicate_request_returns_existing_job(self) -> None:
        first = self.submit()
        second = self.submit()
        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.job_id, second.job_id)

    def test_same_identity_with_different_payload_rejected(self) -> None:
        self.submit()
        changed = valid_raw()
        changed["request_id"] = self.request.request_id
        changed["task"] = "Different content"
        with self.assertRaises(ConflictError):
            self.registry.submit(validate_request(changed, ALLOWED))

    def test_concurrent_submissions_create_one_job(self) -> None:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.registry.submit(self.request), range(16)))
        self.assertEqual(len({result.job_id for result in results}), 1)
        self.assertEqual(sum(result.created for result in results), 1)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_unapproved_execution_claim_rejected(self) -> None:
        submission = self.submit()
        with self.assertRaises(ClaimError):
            self.registry.claim(submission.job_id, "worker-1", self.policy, lambda *args: True)

    def test_approval_bound_to_exact_request_hash(self) -> None:
        submission = self.submit()
        changed_task = valid_raw()
        changed_task["request_id"] = self.request.request_id
        changed_task["task"] = "Changed after submission"
        changed_request = validate_request(changed_task, ALLOWED)
        with self.assertRaises(ApprovalError):
            self.registry.approve(
                submission.job_id, changed_request.request_hash, "local-owner", self.policy
            )

        changed_scope = valid_raw()
        changed_scope["request_id"] = self.request.request_id
        changed_scope["writable_paths"] = ["docs"]
        changed_scope_request = validate_request(changed_scope, ALLOWED)
        with self.assertRaises(ApprovalError):
            self.registry.approve(
                submission.job_id, changed_scope_request.request_hash, "local-owner", self.policy
            )

    def test_invalid_state_transitions_rejected(self) -> None:
        with self.assertRaises(StateTransitionError):
            require_transition(JobState.PENDING_APPROVAL, JobState.RUNNING)
        with self.assertRaises(StateTransitionError):
            require_transition(JobState.AWAITING_VERIFICATION, JobState.APPROVED)

    def test_concurrent_claims_permit_only_one_claimant(self) -> None:
        submission = self.submit()
        self.registry.approve(
            submission.job_id, self.request.request_hash, "local-owner", self.policy
        )

        def claim(index: int):
            try:
                return self.registry.claim(
                    submission.job_id, f"worker-{index}", self.policy, lambda *args: True
                )
            except ClaimError:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(claim, range(8)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)

    def test_state_persists_across_database_reopen(self) -> None:
        submission = self.submit()
        self.registry.approve(
            submission.job_id, self.request.request_hash, "local-owner", self.policy
        )
        reopened = JobRegistry(self.database)
        report = reopened.get_report(submission.job_id)
        self.assertEqual(report.execution_state, JobState.APPROVED.value)
        self.assertEqual(len(reopened.list_events(submission.job_id)), 2)

    def test_ambiguous_dispatch_requires_reconciliation(self) -> None:
        submission, claim = self.approved_claim()
        state = self.registry.record_outcome(
            submission.job_id,
            claim.attempt_id,
            ExecutionOutcome(ProviderStatus.AMBIGUOUS_LAUNCH),
        )
        self.assertEqual(state, JobState.RECONCILIATION_REQUIRED)
        report = self.registry.get_report(submission.job_id)
        self.assertEqual(report.failure_classification, "ambiguous_launch")
        with self.assertRaises(ClaimError):
            self.registry.claim(
                submission.job_id, "worker-2", self.policy, lambda *args: True
            )

    def test_usage_limit_becomes_blocked_with_retry_metadata(self) -> None:
        submission, claim = self.approved_claim()
        state = self.registry.record_outcome(
            submission.job_id,
            claim.attempt_id,
            ExecutionOutcome(
                ProviderStatus.USAGE_LIMIT,
                run_id="run-limit",
                worktree_ref="/srv/broker/worktrees/prepared",
            ),
        )
        self.assertEqual(state, JobState.BLOCKED)
        report = self.registry.get_report(submission.job_id)
        self.assertEqual(report.failure_classification, "provider_usage_limit")
        self.assertFalse(report.retry_metadata["retryable"])
        self.assertIsNone(report.retry_metadata["retry_after_seconds"])
        self.assertEqual(report.executor, "codex-build")

    def test_successful_implementation_requires_verification_and_review(self) -> None:
        submission, claim = self.approved_claim()
        state = self.registry.record_outcome(
            submission.job_id,
            claim.attempt_id,
            ExecutionOutcome(
                ProviderStatus.COMPLETE,
                run_id="run-success",
                worktree_ref="/srv/broker/worktrees/prepared",
                candidate_evidence_id="c" * 64,
            ),
        )
        self.assertEqual(state, JobState.AWAITING_VERIFICATION)
        report = self.registry.get_report(submission.job_id)
        self.assertEqual(report.verification_status, "pending")
        self.assertEqual(report.human_review_status, "not_started")
        self.assertEqual(
            self.registry.record_verification(
                submission.job_id,
                VerificationEvidence(claim.attempt_id, "c" * 64, "d" * 64, True),
                "independent-verifier",
            ),
            JobState.IN_REVIEW,
        )
        self.registry.record_human_review(submission.job_id, True, "human-owner")
        final_report = self.registry.get_report(submission.job_id)
        self.assertEqual(final_report.human_review_status, "accepted")
        self.assertEqual(final_report.execution_state, JobState.IN_REVIEW.value)

    def test_result_serialization_contains_no_credential_fields(self) -> None:
        submission = self.submit()
        serialized = self.registry.get_report(submission.job_id).to_json()
        document = json.loads(serialized)
        forbidden = {"environment", "credentials", "token", "secret", "password", "task"}
        self.assertTrue(forbidden.isdisjoint(document))
        self.assertEqual(document["paperclip_issue_id"], self.request.paperclip_issue_id)

    def test_cancellation_distinguishes_not_started_from_unverified_running(self) -> None:
        not_started = self.submit()
        self.assertEqual(
            self.registry.cancel(not_started.job_id, "local-owner"), JobState.CANCELLED
        )
        self.assertEqual(
            self.registry.get_report(not_started.job_id).failure_classification,
            "cancelled_before_start",
        )

        second_raw = valid_raw()
        second_request = validate_request(second_raw, ALLOWED)
        second = self.registry.submit(second_request)
        self.registry.approve(
            second.job_id, second_request.request_hash, "local-owner", self.policy
        )
        claim = self.registry.claim(
            second.job_id, "worker-2", self.policy, lambda *args: True
        )
        self.registry.record_launch_intent(
            second.job_id, claim.attempt_id, "/srv/broker/worktrees/running"
        )
        self.registry.record_outcome(
            second.job_id,
            claim.attempt_id,
            ExecutionOutcome(
                ProviderStatus.RUNNING,
                run_id="running-1",
                worktree_ref="/srv/broker/worktrees/running",
            ),
        )
        self.assertEqual(
            self.registry.cancel(second.job_id, "local-owner"),
            JobState.RECONCILIATION_REQUIRED,
        )
        self.assertEqual(
            self.registry.get_report(second.job_id).failure_classification,
            "cancellation_termination_unverified",
        )

    def test_events_are_append_only(self) -> None:
        submission = self.submit()
        with closing(sqlite3.connect(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE events SET actor = 'changed' WHERE job_id = ?", (submission.job_id,)
                )

    def test_audit_serialization_is_bounded(self) -> None:
        submission = self.submit()
        events = self.registry.list_events(submission.job_id)
        serialized = bounded_audit(events)
        self.assertEqual(len(json.loads(serialized)), 1)
        with self.assertRaises(ValidationError):
            bounded_audit(events, limit=101)


if __name__ == "__main__":
    unittest.main()
