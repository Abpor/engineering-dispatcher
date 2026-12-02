from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from engineering_dispatcher.codex_build import (
    AdapterTimeoutError, CodexBuildAdapter, CodexBuildConfig, CommandResult,
    ExecutorOutputLimitError, preparation_expectation, validate_preparation_output,
)
from engineering_dispatcher.errors import AmbiguousExecutionError, ExecutorCommandError, ExecutorDisabledError, ValidationError
from engineering_dispatcher.executor import LaunchIntent
from engineering_dispatcher.planning import CODEX_BUILD, CODEX_BUILD_NEW, execution_slug
from engineering_dispatcher.schema import validate_request
from engineering_dispatcher.state import ProviderStatus
from test_schema import valid_raw


class FakeVerifier:
    def __init__(self, result=True): self.result = result
    def verify_worktree(self, *args): return self.result


class FakeRunner:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []
    def run(self, argv, *, env, timeout_seconds, max_output_bytes):
        self.calls.append((argv, dict(env), timeout_seconds, max_output_bytes))
        if not self.results: raise AssertionError("unexpected fake command")
        result = self.results.pop(0)
        if isinstance(result, BaseException): raise result
        if callable(result): result = result()
        return result


class CodexBuildAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name).resolve()
        self.repo, self.worktrees, self.tasks, self.outputs = (root / x for x in ("engineering-dispatcher", "worktrees", "tasks", "outputs"))
        for path in (self.repo, self.worktrees, self.tasks, self.outputs): path.mkdir(parents=True)
        raw = valid_raw(); raw["repository"] = "engineering-dispatcher"
        self.request = validate_request(raw, {"engineering-dispatcher": str(self.repo)})
        self.job_id, self.attempt_id = str(uuid4()), str(uuid4())
        self.slug = execution_slug(self.job_id)
        self.worktree = self.worktrees / f"engineering-dispatcher-{self.slug}"
        self.task_file = self.tasks / f"engineering-dispatcher-{self.slug}.md"
        self.worktree.mkdir()
        self.task_file.write_text("# Codex Build task: generated\n\n<one paragraph>", encoding="utf-8")
        self.config = CodexBuildConfig(str(self.worktrees), str(self.tasks), str(self.outputs), enabled=True)
        self.expectation = preparation_expectation(self.request, str(self.repo), self.job_id, source_branch="main")

    def preparation_document(self):
        return {
            "worktree": str(self.worktree), "branch": f"codex/{self.slug}",
            "base_commit": self.request.base_sha, "base_ref": self.request.base_sha,
            "source_repo": str(self.repo), "source_branch": "main",
            "task_file": str(self.task_file), "filesystem": "zfs", "source_dirty": False,
            "source_dirty_paths": [], "next": f"codex-build --worktree {self.worktree} --task-file {self.task_file}",
        }

    def encoded_preparation(self, **changes):
        value = self.preparation_document(); value.update(changes); return json.dumps(value).encode()

    def validated(self):
        return validate_preparation_output(self.encoded_preparation(), self.expectation, self.config, self.request.task, FakeVerifier())

    def adapter(self, runner, gate=lambda intent: None):
        return CodexBuildAdapter(self.config, runner, worktree_verifier=FakeVerifier(), authorization_gate=gate)

    def reserve_intent(self, adapter, preparation):
        attempt_id = str(uuid4())
        reserved = adapter.reserve_run(attempt_id)
        return LaunchIntent(self.job_id, attempt_id, str(uuid4()), preparation.worktree, reserved.run_id, reserved.output_dir, "a" * 64)

    def write_running_run(self, intent, preparation):
        Path(intent.output_dir, "run.json").write_text(json.dumps({
            "run_id": intent.run_id, "worktree": preparation.worktree, "branch": preparation.branch,
            "base_commit": self.request.base_sha, "start_head": self.request.base_sha,
            "allow": list(self.request.writable_paths), "timeout": self.request.timeout_seconds,
            "task_sha256": preparation.task_sha256, "started_at": "2026-12-02T11:45:56Z", "state": "running",
        }))

    def launch_seed(self, intent, preparation, state="running"):
        def seed():
            self.write_running_run(intent, preparation)
            if state != "running":
                run = json.loads(Path(intent.output_dir, "run.json").read_text())
                run.update({
                    "state": state, "ended_at": "2026-12-02T11:46:48Z",
                    "termination": "exited", "runtime_alive_at_finalize": False,
                    "survivors_terminated": False,
                })
                Path(intent.output_dir, "run.json").write_text(json.dumps(run))
            return CommandResult(0)
        return seed

    def status(self, intent, preparation, *, state="running", unit_state="active", active=True, **changes):
        value = {
            "run_id": intent.run_id, "state": state, "failure_kind": None,
            "termination": None if state == "running" else "exited", "retry_after": None,
            "thread_id": "private", "worktree": preparation.worktree, "branch": preparation.branch,
            "base_commit": self.request.base_sha, "head": self.request.base_sha,
            "current_head": self.request.base_sha, "parent_run": None, "lock_held": active,
            "wrapper_pid_alive": active, "child_pid_alive": active, "pgid_alive": active,
            "unit_active": active, "unit_state": unit_state, "drift": [],
            "verdict": state, "resumable": False, "resume_blockers": [], "isolation": "systemd",
        }
        value.update(changes); return json.dumps(value).encode()

    def test_preparation_accepts_actual_extra_fields_installs_and_verifies_task(self):
        preparation = self.validated()
        self.assertEqual(self.task_file.read_bytes(), self.request.task.encode())
        self.assertEqual(self.task_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(preparation.base_ref, self.request.base_sha)
        self.assertEqual(preparation.task_sha256, hashlib.sha256(self.request.task.encode()).hexdigest())

    def test_generated_file_must_be_skeleton_not_preinstalled_task(self):
        self.task_file.write_text(self.request.task)
        with self.assertRaises(ValidationError): self.validated()

    def test_incorrect_repository_commit_branch_or_unknown_preparation_field_rejected(self):
        for changes in ({"source_repo": str(self.repo / "other")}, {"base_commit": "b" * 40}, {"branch": "codex/wrong"}, {"source_dirty": True}, {"source_dirty_paths": ["x"]}, {"extra": 1}):
            self.task_file.write_text("# Codex Build task: generated")
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                validate_preparation_output(self.encoded_preparation(**changes), self.expectation, self.config, self.request.task, FakeVerifier())

    def test_prepare_uses_exact_base_and_never_executes_next(self):
        runner = FakeRunner([CommandResult(0, self.encoded_preparation())])
        self.adapter(runner).prepare(self.request, self.job_id, self.expectation)
        argv = runner.calls[0][0]
        self.assertEqual(argv[0], CODEX_BUILD_NEW)
        self.assertEqual(argv[argv.index("--base") + 1], self.request.base_sha)
        self.assertNotIn(self.preparation_document()["next"], argv)

    def test_explicit_output_is_exclusive_and_fixed_argv_environment_is_qualified(self):
        preparation = self.validated()
        runner = FakeRunner([]); adapter = self.adapter(runner)
        intent = self.reserve_intent(adapter, preparation)
        runner.results = [self.launch_seed(intent, preparation), CommandResult(0, self.status(intent, preparation))]
        outcome = adapter.launch(self.request, preparation, intent)
        self.assertEqual(outcome.status, ProviderStatus.RUNNING)
        argv, env, timeout, _ = runner.calls[0]
        self.assertEqual(argv[0], CODEX_BUILD); self.assertIn("--out", argv)
        self.assertEqual(argv[argv.index("--out") + 1], intent.output_dir)
        self.assertEqual(env, {"HOME": "/root", "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"})
        self.assertGreater(timeout, self.request.timeout_seconds)
        with self.assertRaises(ValidationError): adapter.reserve_run(intent.attempt_id)

    def test_task_is_revalidated_immediately_before_launch(self):
        preparation = self.validated(); adapter = self.adapter(FakeRunner([]))
        intent = self.reserve_intent(adapter, preparation)
        self.task_file.write_text("changed")
        with self.assertRaises(ValidationError): adapter.launch(self.request, preparation, intent)

    def test_live_or_unknown_activity_cannot_be_terminal_success(self):
        for active, unit_state in ((True, "active"), (False, None)):
            self.task_file.write_text("# Codex Build task: generated")
            preparation = self.validated(); runner = FakeRunner([]); adapter = self.adapter(runner)
            intent = self.reserve_intent(adapter, preparation)
            runner.results = [self.launch_seed(intent, preparation, "complete"), CommandResult(0, self.status(intent, preparation, state="complete", active=active, unit_state=unit_state, verdict="complete"))]
            with self.subTest(active=active, unit_state=unit_state), self.assertRaises(AmbiguousExecutionError):
                adapter.launch(self.request, preparation, intent)

    def test_post_launch_timeout_and_output_overflow_remain_ambiguous(self):
        for failure in (AdapterTimeoutError("timeout"), ExecutorOutputLimitError("overflow")):
            self.task_file.write_text("# Codex Build task: generated")
            preparation = self.validated(); runner = FakeRunner([failure, CommandResult(2)])
            adapter = self.adapter(runner); intent = self.reserve_intent(adapter, preparation)
            with self.subTest(failure=type(failure).__name__), self.assertRaises(AmbiguousExecutionError):
                adapter.launch(self.request, preparation, intent)

    def test_nonzero_exit_reconciles_usage_limit_without_retry(self):
        preparation = self.validated(); runner = FakeRunner([]); adapter = self.adapter(runner)
        intent = self.reserve_intent(adapter, preparation)
        status = self.status(intent, preparation, state="usage_limit", active=False, unit_state="inactive", verdict="usage_limit", failure_kind="usage_limit", retry_after="2026-12-04T00:00:00Z")
        def failed_launch():
            self.launch_seed(intent, preparation, "usage_limit")()
            return CommandResult(2)
        runner.results = [failed_launch, CommandResult(0, status)]
        outcome = adapter.launch(self.request, preparation, intent)
        self.assertEqual(outcome.status, ProviderStatus.USAGE_LIMIT)
        self.assertEqual(outcome.retry_after_at, "2026-12-04T00:00:00Z")

    def test_precreation_failure_distinct_and_disabled_default_invokes_nothing(self):
        disabled = CodexBuildConfig(str(self.worktrees), str(self.tasks), str(self.outputs))
        with patch("subprocess.Popen") as invoked, self.assertRaises(ExecutorDisabledError):
            CodexBuildAdapter(disabled).prepare(self.request, self.job_id, self.expectation)
        invoked.assert_not_called()
        self.task_file.write_text("# Codex Build task: generated")
        preparation = self.validated(); adapter = self.adapter(FakeRunner([OSError("exec")]))
        intent = self.reserve_intent(adapter, preparation)
        with self.assertRaises(ExecutorCommandError): adapter.launch(self.request, preparation, intent)


if __name__ == "__main__": unittest.main()
