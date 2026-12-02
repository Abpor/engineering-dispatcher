from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from uuid import uuid4

from engineering_dispatcher.codex_build import CodexBuildConfig, ReservedRun, ValidatedPreparation
from engineering_dispatcher.errors import ClaimError, ExecutorDisabledError
from engineering_dispatcher.executor import ExecutionOutcome
from engineering_dispatcher.orchestration import LocalExecutionBroker
from engineering_dispatcher.policy import GitHistoryVerifier, RepositoryPolicy
from engineering_dispatcher.registry import JobRegistry
from engineering_dispatcher.state import JobState, ProviderStatus
from test_schema import valid_raw


class HistoryVerifierTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="."); self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.repo = root / "repo"; self.repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.invalid"], check=True, capture_output=True)
        (self.repo / "README").write_text("one")
        subprocess.run(["git", "-C", str(self.repo), "add", "README"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "base"], check=True, capture_output=True)
        self.sha = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        self.verifier = GitHistoryVerifier()

    def test_commit_must_be_reachable_from_exact_configured_branch(self):
        policy = "commit-reachable-from-configured-source-branch"
        self.assertTrue(self.verifier(str(self.repo), self.sha, policy, "main"))
        self.assertFalse(self.verifier(str(self.repo), self.sha, policy, "master"))
        self.assertFalse(self.verifier(str(self.repo), "f" * 40, policy, "main"))
        self.assertFalse(self.verifier(str(self.repo / "missing"), self.sha, policy, "main"))

    def test_linked_worktree_identity_branch_head_and_cleanliness(self):
        worktree = self.repo.parent / "linked"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-b", "codex/test", str(worktree), self.sha], check=True, capture_output=True)
        self.assertTrue(self.verifier.verify_worktree(str(worktree), str(self.repo), "codex/test", self.sha))
        (worktree / "README").write_text("dirty")
        self.assertFalse(self.verifier.verify_worktree(str(worktree), str(self.repo), "codex/test", self.sha))


class FakeAdapter:
    def __init__(self, config):
        self.config = config; self.authorization_gate = None; self.intent = None
    def prepare(self, request, job_id, expectation):
        return ValidatedPreparation(
            expectation.repository_path + "-worktree", expectation.branch, request.base_sha,
            request.base_sha, expectation.repository_path, expectation.source_branch,
            expectation.repository_path + "-task.md", self.config.filesystem,
            hashlib.sha256(request.task.encode()).hexdigest(),
        )
    def reserve_run(self, attempt_id):
        run_id = "broker-" + attempt_id.replace("-", "")
        return ReservedRun(run_id, str(Path(self.config.output_root) / run_id))
    def launch(self, request, preparation, intent):
        self.intent = intent
        self.authorization_gate(intent)
        return ExecutionOutcome(ProviderStatus.USAGE_LIMIT, intent.run_id, preparation.worktree)


class LocalOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="."); self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve(); self.repo = root / "repo"; self.repo.mkdir()
        for name in ("worktrees", "tasks", "runs"): (root / name).mkdir()
        self.registry = JobRegistry(root / "registry.sqlite3")
        self.policy = RepositoryPolicy.create({"repository": str(self.repo)}, history_branches={"repository": "main"})
        self.config = CodexBuildConfig(str(root / "worktrees"), str(root / "tasks"), str(root / "runs"), enabled=True)
        self.adapter = FakeAdapter(self.config)
        self.broker = LocalExecutionBroker(self.registry, self.policy, self.adapter, history_verifier=lambda *args: True)
        self.raw = valid_raw(); self.raw["request_id"] = str(uuid4()); self.raw["repository"] = "repository"

    def test_explicit_submit_approve_claim_execute_lifecycle_and_replay_rejection(self):
        submission = self.broker.submit(self.raw)
        self.broker.approve(submission.job_id, submission.request_hash, "owner")
        outcome = self.broker.execute_approved(submission.job_id)
        self.assertEqual(outcome.status, ProviderStatus.USAGE_LIMIT)
        self.assertEqual(self.registry.get_report(submission.job_id).execution_state, JobState.BLOCKED.value)
        with self.assertRaises(ClaimError):
            self.registry.authorize_launch(self.adapter.intent, self.adapter.intent.dispatch_session)
        with self.assertRaises(ClaimError):
            self.registry.claim(submission.job_id, "again", self.policy, lambda *args: True)

    def test_unapproved_and_disabled_execution_are_rejected_before_launch(self):
        submission = self.broker.submit(self.raw)
        with self.assertRaises(ClaimError): self.broker.execute_approved(submission.job_id)
        disabled = FakeAdapter(CodexBuildConfig(self.config.worktree_root, self.config.task_root, self.config.output_root))
        broker = LocalExecutionBroker(self.registry, self.policy, disabled, history_verifier=lambda *args: True)
        with self.assertRaises(ExecutorDisabledError): broker.execute_approved(submission.job_id)


if __name__ == "__main__": unittest.main()
