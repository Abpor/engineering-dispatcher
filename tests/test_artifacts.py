from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from engineering_dispatcher.artifacts import ARTIFACT_LIMITS, ArtifactError, collect_artifacts, read_artifact


class ArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        self.output_root = Path(self.temporary.name).resolve() / "runs"
        self.output_root.mkdir()
        self.run_id = "20261203-004556-testrepo-eng1"
        self.root = self.output_root / self.run_id
        self.root.mkdir(mode=0o700)
        self.worktree = "/var/lib/codex-build/worktrees/testrepo-eng1"
        self.branch = "codex/eng1"
        self.base = "a" * 40
        self.task_hash = "b" * 64
        self.request_hash = "c" * 64
        self.attempt_id = "11111111-1111-4111-8111-111111111111"

    def write_json(self, name: str, value: object) -> None:
        (self.root / name).write_text(json.dumps(value), encoding="utf-8")

    def valid_fixture(self) -> None:
        self.write_json("run.json", {
            "run_id": self.run_id, "worktree": self.worktree, "branch": self.branch,
            "base_commit": self.base, "start_head": self.base, "allow": ["src"],
            "timeout": 600, "task_sha256": self.task_hash, "parent_run": None,
            "wrapper_pid": 123, "boot_id": "redacted", "unit_name": "redacted",
            "isolation": "redacted", "started_at": "2026-12-02T11:45:56Z",
            "state": "complete", "child_pid": 124, "thread_id": "redacted",
            "failure_kind": None, "termination": "exited", "retry_after": None,
            "ended_at": "2026-12-02T11:46:48Z", "exit_code": 0,
            "survivors_terminated": False, "runtime_alive_at_finalize": False,
        })
        self.write_json("summary.json", {
            "status": "success", "problems": [], "exit_code": 0, "duration_s": 52,
            "worktree": self.worktree, "branch": self.branch, "base_commit": self.base,
            "changed_files": [{"status": "M", "path": "src/slug.py"}],
            "excluded": [], "scope_violations": [], "codex_report": "raw and private",
            "artifacts": {"diff.patch": "raw", "events.jsonl": "raw"},
            "thread_id": "private", "failure_kind": None, "termination": "exited",
            "retry_after": None, "allow": ["src"], "parent_run": None,
            "state": "complete", "truncated": False, "hash_limit": 5000,
        })
        self.write_json("manifest.json", {
            "base_commit": self.base, "head": self.base,
            "generated_at": "2026-12-02T11:46:48Z", "tree_sha256": "d" * 64,
            "files": [{"path": "src/slug.py", "kind": "file", "sha256": "e" * 64,
                       "size": 741, "mode": "100644", "mtime_ns": 1}],
            "excluded": [], "consistency_problems": [], "truncated": False,
            "hash_limit": 5000,
        })
        self.write_json("artifact-problems.json", [])
        (self.root / "diff.patch").write_text("private patch bytes", encoding="utf-8")

    def collect(self):
        return collect_artifacts(
            self.root, self.run_id, request_hash=self.request_hash,
            attempt_id=self.attempt_id, expected_worktree=self.worktree,
            expected_branch=self.branch, expected_base_commit=self.base,
            expected_task_sha256=self.task_hash, expected_allow=("src",),
            expected_timeout=600, trusted_root=self.output_root,
        )

    def test_real_historical_schemas_and_empty_problem_array(self) -> None:
        self.valid_fixture()
        evidence = self.collect()
        public = evidence.public_fields()
        self.assertEqual(public["changed_file_count"], 1)
        self.assertEqual(public["problem_count"], 0)
        encoded = json.dumps(public)
        self.assertNotIn("private patch", encoded)
        self.assertNotIn("codex_report", encoded)
        self.assertNotIn("thread_id", encoded)

    def test_missing_truncated_conflicting_or_unhealthy_evidence_rejected(self) -> None:
        mutations = ("missing", "truncated", "conflict", "problem")
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                for child in self.root.iterdir():
                    child.unlink()
                self.valid_fixture()
                if mutation == "missing":
                    (self.root / "summary.json").unlink()
                elif mutation == "truncated":
                    summary = json.loads((self.root / "summary.json").read_text())
                    summary["truncated"] = True
                    self.write_json("summary.json", summary)
                elif mutation == "conflict":
                    run = json.loads((self.root / "run.json").read_text())
                    run["task_sha256"] = "f" * 64
                    self.write_json("run.json", run)
                else:
                    self.write_json("artifact-problems.json", [{"artifact": "diff.patch"}])
                with self.assertRaises(ArtifactError):
                    self.collect()

    def test_symlink_hardlink_fifo_and_oversize_are_rejected_without_blocking(self) -> None:
        target = self.root / "target"
        target.write_text("{}")
        for kind in ("symlink", "hardlink", "fifo"):
            path = self.root / "run.json"
            if path.exists() or path.is_symlink():
                path.unlink()
            with self.subTest(kind=kind):
                if kind == "symlink":
                    path.symlink_to(target)
                elif kind == "hardlink":
                    os.link(target, path)
                else:
                    os.mkfifo(path)
                with self.assertRaises(ArtifactError):
                    read_artifact(self.root, "run.json", trusted_root=self.output_root)
                path.unlink()
        oversized = self.root / "diff.patch"
        oversized.write_bytes(b"x" * (ARTIFACT_LIMITS["diff.patch"] + 1))
        with self.assertRaises(ArtifactError):
            read_artifact(self.root, "diff.patch", trusted_root=self.output_root)

    def test_unsafe_directory_and_traversal_names_rejected(self) -> None:
        with self.assertRaises(ArtifactError):
            read_artifact(self.root, "../run.json", trusted_root=self.output_root)
        alias = self.output_root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ArtifactError):
            read_artifact(alias, "run.json", trusted_root=self.output_root)

    def test_candidate_identity_ignores_irrelevant_run_status_metadata(self) -> None:
        self.valid_fixture()
        first = self.collect().candidate_evidence_id
        run = json.loads((self.root / "run.json").read_text())
        run["thread_id"] = "different private observation"
        run["wrapper_pid"] = 999
        self.write_json("run.json", run)
        self.assertEqual(first, self.collect().candidate_evidence_id)


if __name__ == "__main__":
    unittest.main()
