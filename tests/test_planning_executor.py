from __future__ import annotations

import unittest
from uuid import uuid4

from engineering_dispatcher.executor import ExecutionOutcome, SimulatedExecutor
from engineering_dispatcher.planning import (
    CODEX_BUILD,
    CODEX_BUILD_NEW,
    implementation_plan,
    prepare_plan,
    resume_plan,
    status_plan,
    execution_slug,
    worktree_name,
)
from engineering_dispatcher.schema import validate_request
from engineering_dispatcher.state import ProviderStatus

from test_schema import ALLOWED, valid_raw


class PlanningAndExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.request = validate_request(valid_raw(), ALLOWED)
        self.job_id = str(uuid4())

    def test_command_plans_are_fixed_argv_arrays(self) -> None:
        prepare = prepare_plan(self.request, ALLOWED["broker-core"], self.job_id)
        implement = implementation_plan(
            self.request,
            "/srv/broker/worktrees/repository-broker-test",
            "/srv/broker/tasks/repository-broker-test.md",
            "/srv/broker/runs/broker-test",
        )
        self.assertIsInstance(prepare.argv, tuple)
        self.assertEqual(prepare.argv[0], CODEX_BUILD_NEW)
        self.assertEqual(implement.argv[0], CODEX_BUILD)
        self.assertNotIn("sh", prepare.argv)
        self.assertNotIn("-c", implement.argv)
        self.assertEqual(implement.argv.count("--allow"), 2)
        self.assertIn(execution_slug(self.job_id), prepare.argv)

    def test_status_and_resume_validate_run_identity(self) -> None:
        self.assertEqual(status_plan("run-123").argv[-1], "--json")
        self.assertEqual(resume_plan("run-123").argv[-1], "run-123")

    def test_worktree_name_matches_installed_repository_sanitization(self) -> None:
        self.assertEqual(
            worktree_name("/srv/repos/Engineering_Dispatcher.v2", "broker-test"),
            "engineering-dispatcher-v2-broker-test",
        )

    def test_simulated_executor_requires_no_network_or_model_access(self) -> None:
        outcome = ExecutionOutcome(ProviderStatus.COMPLETE, run_id="sim-run")
        executor = SimulatedExecutor((outcome,))
        plan = implementation_plan(
            self.request,
            "/srv/broker/worktrees/repository-broker-test",
            "/srv/broker/tasks/repository-broker-test.md",
            "/srv/broker/runs/broker-test",
        )
        self.assertIs(executor.execute(plan), outcome)
        self.assertEqual(executor.identifier, "codex-build")
        self.assertEqual(executor.seen_plans, [plan])
        self.assertFalse(hasattr(executor, "session"))
        self.assertFalse(hasattr(executor, "model"))


if __name__ == "__main__":
    unittest.main()
