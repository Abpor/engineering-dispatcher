from __future__ import annotations

from pathlib import Path
import json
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
from engineering_dispatcher.executor import ExecutionOutcome, RetryMetadata
from engineering_dispatcher.policy import RepositoryPolicy
from engineering_dispatcher.registry import JobRegistry, VerificationEvidence
from engineering_dispatcher.schema import validate_request
from engineering_dispatcher.state import JobState, ProviderStatus

from test_schema import ALLOWED, valid_raw


class RegistryReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "registry.sqlite3"
        self.registry = JobRegistry(self.database)
        self.request = validate_request(valid_raw(), ALLOWED)
        self.policy = RepositoryPolicy.create(ALLOWED)

    def claimed(self, *, launch: bool = True):
        submission = self.registry.submit(self.request)
        self.registry.approve(
            submission.job_id, self.request.request_hash, "owner", self.policy
        )
        claim = self.registry.claim(
            submission.job_id, "worker", self.policy, lambda *args: True
        )
        if launch:
            self.registry.record_launch_intent(
                submission.job_id, claim.attempt_id, "/srv/broker/worktrees/candidate"
            )
        return submission, claim

    def running(self):
        submission, claim = self.claimed()
        outcome = ExecutionOutcome(
            ProviderStatus.RUNNING,
            run_id="run-identity",
            worktree_ref="/srv/broker/worktrees/candidate",
        )
        self.registry.record_outcome(submission.job_id, claim.attempt_id, outcome)
        return submission, claim, outcome

    def completed(self):
        submission, claim = self.claimed()
        outcome = ExecutionOutcome(
            ProviderStatus.COMPLETE,
            run_id="run-terminal",
            worktree_ref="/srv/broker/worktrees/candidate",
            candidate_evidence_id="a" * 64,
        )
        self.registry.record_outcome(submission.job_id, claim.attempt_id, outcome)
        return submission, claim, outcome

    def test_changed_repository_mapping_or_effective_policy_requires_new_approval(self) -> None:
        submission = self.registry.submit(self.request)
        self.registry.approve(
            submission.job_id, self.request.request_hash, "owner", self.policy
        )
        changed_mapping = RepositoryPolicy.create(
            {"broker-core": "/srv/repos/replaced-broker-core"}
        )
        with self.assertRaises(ApprovalError):
            self.registry.claim(
                submission.job_id, "worker", changed_mapping, lambda *args: True
            )
        changed_policy = RepositoryPolicy.create(ALLOWED, policy_version="v2")
        with self.assertRaises(ApprovalError):
            self.registry.claim(
                submission.job_id, "worker", changed_policy, lambda *args: True
            )

    def test_commit_must_belong_to_authorized_history(self) -> None:
        submission = self.registry.submit(self.request)
        self.registry.approve(
            submission.job_id, self.request.request_hash, "owner", self.policy
        )
        seen = []

        def reject_history(repository_path, commit, history_policy, history_branch):
            seen.append((repository_path, commit, history_policy, history_branch))
            return False

        with self.assertRaises(ApprovalError):
            self.registry.claim(submission.job_id, "worker", self.policy, reject_history)
        self.assertEqual(seen[0][1], self.request.base_sha)
        self.assertEqual(
            seen[0][2], "commit-reachable-from-configured-source-branch"
        )

    def test_execution_gate_revalidates_complete_stored_request(self) -> None:
        submission = self.registry.submit(self.request)
        self.registry.approve(
            submission.job_id, self.request.request_hash, "owner", self.policy
        )
        tampered = self.request.canonical_dict()
        tampered["environment"] = {"TOKEN": "injected"}
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE jobs SET request_json = ? WHERE job_id = ?",
                (json.dumps(tampered), submission.job_id),
            )
        with self.assertRaises(ValidationError):
            self.registry.claim(
                submission.job_id, "worker", self.policy, lambda *args: True
            )

    def test_resolved_repository_destination_change_invalidates_approval(self) -> None:
        root = Path(self.temporary.name)
        first = root / "repository-one"
        second = root / "repository-two"
        first.mkdir()
        second.mkdir()
        configured = root / "configured-repository"
        configured.symlink_to(first, target_is_directory=True)
        raw = valid_raw()
        request = validate_request(raw, {"broker-core": str(configured)})
        policy = RepositoryPolicy.create({"broker-core": str(configured)})
        submission = self.registry.submit(request)
        self.registry.approve(submission.job_id, request.request_hash, "owner", policy)
        configured.unlink()
        configured.symlink_to(second, target_is_directory=True)
        with self.assertRaises(ApprovalError):
            self.registry.claim(
                submission.job_id, "worker", policy, lambda *args: True
            )

    def test_repeated_running_is_idempotent_and_run_substitution_fails(self) -> None:
        submission, claim, outcome = self.running()
        count = len(self.registry.list_events(submission.job_id))
        self.assertEqual(
            self.registry.record_outcome(submission.job_id, claim.attempt_id, outcome),
            JobState.RUNNING,
        )
        self.assertEqual(len(self.registry.list_events(submission.job_id)), count)
        with self.assertRaises(ConflictError):
            self.registry.record_outcome(
                submission.job_id,
                claim.attempt_id,
                ExecutionOutcome(
                    ProviderStatus.RUNNING,
                    run_id="substituted",
                    worktree_ref="/srv/broker/worktrees/candidate",
                ),
            )

    def test_terminal_replay_is_idempotent_and_conflict_fails_closed(self) -> None:
        submission, claim, outcome = self.completed()
        event_count = len(self.registry.list_events(submission.job_id))
        self.assertEqual(
            self.registry.record_outcome(submission.job_id, claim.attempt_id, outcome),
            JobState.AWAITING_VERIFICATION,
        )
        self.assertEqual(len(self.registry.list_events(submission.job_id)), event_count)
        with self.assertRaises(ConflictError):
            self.registry.record_outcome(
                submission.job_id,
                claim.attempt_id,
                ExecutionOutcome(
                    ProviderStatus.FAILED,
                    run_id="run-terminal",
                    worktree_ref="/srv/broker/worktrees/candidate",
                ),
            )

    def test_ambiguous_launch_survives_restart_and_reconciles_without_relaunch(self) -> None:
        submission, claim = self.claimed()
        ambiguous = ExecutionOutcome(
            ProviderStatus.AMBIGUOUS_LAUNCH,
            worktree_ref="/srv/broker/worktrees/candidate",
        )
        self.registry.record_outcome(submission.job_id, claim.attempt_id, ambiguous)
        reopened = JobRegistry(self.database)
        with self.assertRaises(StateTransitionError):
            reopened.record_launch_intent(
                submission.job_id, claim.attempt_id, "/srv/broker/worktrees/candidate"
            )
        state = reopened.reconcile_outcome(
            submission.job_id,
            claim.attempt_id,
            ExecutionOutcome(
                ProviderStatus.RUNNING,
                run_id="recovered-run",
                worktree_ref="/srv/broker/worktrees/candidate",
            ),
        )
        self.assertEqual(state, JobState.RUNNING)

    def test_launch_observation_requires_durable_intent_but_prelaunch_failure_does_not(self) -> None:
        submission, claim = self.claimed(launch=False)
        with self.assertRaises(ClaimError):
            self.registry.record_outcome(
                submission.job_id,
                claim.attempt_id,
                ExecutionOutcome(ProviderStatus.RUNNING, run_id="run-without-intent"),
            )
        self.assertEqual(
            self.registry.record_outcome(
                submission.job_id,
                claim.attempt_id,
                ExecutionOutcome(ProviderStatus.FAILED),
            ),
            JobState.BLOCKED,
        )

    def test_verification_must_bind_attempt_candidate_and_manifest(self) -> None:
        submission, claim, _ = self.completed()
        with self.assertRaises(ValidationError):
            self.registry.record_verification(
                submission.job_id,
                VerificationEvidence(claim.attempt_id, "b" * 64, "c" * 64, True),
                "verifier",
            )
        self.assertEqual(
            self.registry.record_verification(
                submission.job_id,
                VerificationEvidence(claim.attempt_id, "a" * 64, "c" * 64, True),
                "verifier",
            ),
            JobState.IN_REVIEW,
        )

    def test_identical_human_review_is_idempotent_but_conflict_is_rejected(self) -> None:
        submission, claim, _ = self.completed()
        self.registry.record_verification(
            submission.job_id,
            VerificationEvidence(claim.attempt_id, "a" * 64, "c" * 64, True),
            "verifier",
        )
        self.registry.record_human_review(submission.job_id, True, "owner")
        event_count = len(self.registry.list_events(submission.job_id))
        self.registry.record_human_review(submission.job_id, True, "owner")
        self.assertEqual(len(self.registry.list_events(submission.job_id)), event_count)
        with self.assertRaises(ConflictError):
            self.registry.record_human_review(submission.job_id, False, "owner")

    def test_untyped_retry_reason_and_out_of_contract_delay_rejected(self) -> None:
        submission, claim = self.claimed()
        with self.assertRaises(ValidationError):
            self.registry.record_outcome(
                submission.job_id,
                claim.attempt_id,
                ExecutionOutcome(
                    ProviderStatus.USAGE_LIMIT,
                    retry=RetryMetadata(True, 1, None),
                ),
            )
        with self.assertRaises(ValidationError):
            self.registry.record_outcome(
                submission.job_id,
                claim.attempt_id,
                ExecutionOutcome(
                    ProviderStatus.USAGE_LIMIT,
                    retry=RetryMetadata(True, 3600, "raw provider string"),  # type: ignore[arg-type]
                ),
            )


if __name__ == "__main__":
    unittest.main()
