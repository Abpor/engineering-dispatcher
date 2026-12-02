"""Race-resistant parsing of the installed Codex Build artifact contract."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import stat
from typing import Any

from .errors import ArtifactError
from .planning import status_plan

ARTIFACT_LIMITS = {
    "run.json": 128 * 1024,
    "summary.json": 256 * 1024,
    "manifest.json": 512 * 1024,
    "diff.patch": 2 * 1024 * 1024,
    "artifact-problems.json": 128 * 1024,
}
MAX_ARTIFACT_BYTES = sum(ARTIFACT_LIMITS.values())
REQUIRED_ARTIFACTS = frozenset(ARTIFACT_LIMITS)


@dataclass(frozen=True, slots=True)
class ArtifactEvidence:
    run_id: str
    state: str
    candidate_evidence_id: str
    manifest_sha256: str
    diff_sha256: str
    files: tuple[tuple[str, int, str], ...]
    changed_file_count: int
    problem_count: int
    started_at: str
    ended_at: str

    def public_fields(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "state": self.state,
            "candidate_evidence_id": self.candidate_evidence_id,
            "manifest_sha256": self.manifest_sha256,
            "diff_sha256": self.diff_sha256,
            "changed_file_count": self.changed_file_count,
            "problem_count": self.problem_count,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "artifacts": [
                {"name": name, "size": size, "sha256": digest}
                for name, size, digest in self.files
            ],
        }


def _validate_name(name: str) -> None:
    if not isinstance(name, str) or name not in ARTIFACT_LIMITS:
        raise ArtifactError("artifact name is not in the fixed allowlist")


def _open_directory(directory: str | Path, owner_uid: int, trusted_root: str | Path | None) -> int:
    path = Path(directory)
    if not path.is_absolute() or ".." in path.parts:
        raise ArtifactError("artifact directory path is unsafe")
    if trusted_root is not None and path.parent != Path(trusted_root):
        raise ArtifactError("artifact directory is outside the trusted run root")
    try:
        if str(path.resolve(strict=True)) != str(path):
            raise ArtifactError("artifact directory is not canonical")
        fd = os.open(
            os.fspath(path), os.O_RDONLY | os.O_DIRECTORY
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    except ArtifactError:
        raise
    except OSError as exc:
        raise ArtifactError("artifact directory could not be safely opened") from exc
    metadata = os.fstat(fd)
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != owner_uid:
        os.close(fd)
        raise ArtifactError("artifact directory has unexpected type or ownership")
    return fd


def _read_at(directory_fd: int, name: str, owner_uid: int) -> bytes:
    _validate_name(name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags, dir_fd=directory_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ArtifactError(f"artifact {name} could not be safely opened") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != owner_uid or before.st_nlink != 1:
            raise ArtifactError(f"artifact {name} has unexpected type, ownership, or links")
        limit = ARTIFACT_LIMITS[name]
        if before.st_size > limit:
            raise ArtifactError(f"artifact {name} exceeds its size limit")
        content = bytearray()
        while len(content) <= limit:
            chunk = os.read(fd, min(64 * 1024, limit + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
        if len(content) > limit:
            raise ArtifactError(f"artifact {name} exceeds its size limit")
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ArtifactError(f"artifact {name} changed while it was read")
        return bytes(content)
    finally:
        os.close(fd)


def _json(content: bytes, name: str) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result
    try:
        return json.loads(content.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ArtifactError(f"artifact {name} is not valid UTF-8 JSON") from exc


def _object(document: Any, name: str, required: set[str]) -> dict[str, Any]:
    if not isinstance(document, dict) or not required.issubset(document):
        raise ArtifactError(f"artifact {name} is missing required installed-contract fields")
    return document


def _timestamp(value: Any, label: str) -> str:
    if not isinstance(value, str) or len(value) > 64:
        raise ArtifactError(f"{label} timestamp is invalid")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ArtifactError(f"{label} timestamp is invalid") from exc
    return value


def read_artifact(directory: str | Path, name: str, *, owner_uid: int | None = None, trusted_root: str | Path | None = None) -> bytes:
    _validate_name(name)
    uid = os.getuid() if owner_uid is None else owner_uid
    directory_fd = _open_directory(directory, uid, trusted_root)
    try:
        return _read_at(directory_fd, name, uid)
    finally:
        os.close(directory_fd)


def load_run_metadata(directory: str | Path, expected_run_id: str, *, owner_uid: int | None = None, trusted_root: str | Path | None = None) -> dict[str, Any]:
    status_plan(expected_run_id)
    run = _object(
        _json(read_artifact(directory, "run.json", owner_uid=owner_uid, trusted_root=trusted_root), "run.json"),
        "run.json",
        {"run_id", "worktree", "branch", "base_commit", "start_head", "allow", "timeout", "task_sha256", "started_at", "state"},
    )
    if run["run_id"] != expected_run_id:
        raise ArtifactError("run metadata has a conflicting run identity")
    return run


def collect_artifacts(
    directory: str | Path,
    expected_run_id: str,
    *,
    request_hash: str,
    attempt_id: str,
    expected_worktree: str,
    expected_branch: str,
    expected_base_commit: str,
    expected_task_sha256: str,
    expected_allow: tuple[str, ...],
    expected_timeout: int,
    owner_uid: int | None = None,
    trusted_root: str | Path | None = None,
) -> ArtifactEvidence:
    status_plan(expected_run_id)
    if not all(isinstance(value, str) and value for value in (request_hash, attempt_id)):
        raise ArtifactError("candidate binding identifiers are invalid")
    path = Path(directory)
    if path.name != expected_run_id:
        raise ArtifactError("trusted run directory does not match the expected run identity")
    uid = os.getuid() if owner_uid is None else owner_uid
    directory_fd = _open_directory(path, uid, trusted_root)
    contents: dict[str, bytes] = {}
    total = 0
    try:
        for name in ARTIFACT_LIMITS:
            try:
                content = _read_at(directory_fd, name, uid)
            except FileNotFoundError:
                continue
            contents[name] = content
            total += len(content)
            if total > MAX_ARTIFACT_BYTES:
                raise ArtifactError("aggregate artifact content exceeds its size limit")
    finally:
        os.close(directory_fd)
    if REQUIRED_ARTIFACTS - set(contents):
        raise ArtifactError("required execution evidence is missing")

    run = _object(_json(contents["run.json"], "run.json"), "run.json", {
        "run_id", "worktree", "branch", "base_commit", "start_head", "allow", "timeout", "task_sha256", "started_at", "state", "ended_at", "exit_code", "failure_kind", "termination", "runtime_alive_at_finalize", "survivors_terminated",
    })
    summary = _object(_json(contents["summary.json"], "summary.json"), "summary.json", {
        "status", "problems", "exit_code", "duration_s", "worktree", "branch", "base_commit", "changed_files", "excluded", "scope_violations", "artifacts", "failure_kind", "termination", "allow", "state", "truncated",
    })
    manifest = _object(_json(contents["manifest.json"], "manifest.json"), "manifest.json", {
        "base_commit", "head", "generated_at", "tree_sha256", "files", "excluded", "consistency_problems", "truncated", "hash_limit",
    })
    problems = _json(contents["artifact-problems.json"], "artifact-problems.json")
    if not isinstance(problems, list):
        raise ArtifactError("artifact-problems.json must be the installed array form")
    for collection in (
        summary.get("problems"), summary.get("changed_files"), summary.get("excluded"),
        summary.get("scope_violations"), manifest.get("files"), manifest.get("excluded"),
        manifest.get("consistency_problems"),
    ):
        if not isinstance(collection, list):
            raise ArtifactError("artifact collection fields have invalid types")
    if (
        not isinstance(summary.get("status"), str)
        or type(summary.get("duration_s")) is not int
        or not isinstance(summary.get("artifacts"), dict)
        or not isinstance(manifest.get("tree_sha256"), str)
        or len(manifest["tree_sha256"]) != 64
        or type(manifest.get("hash_limit")) is not int
    ):
        raise ArtifactError("summary or manifest scalar fields are invalid")
    expected = (
        (run.get("run_id"), expected_run_id), (run.get("worktree"), expected_worktree),
        (run.get("branch"), expected_branch), (run.get("base_commit"), expected_base_commit),
        (run.get("start_head"), expected_base_commit), (run.get("task_sha256"), expected_task_sha256),
        (run.get("allow"), list(expected_allow)), (run.get("timeout"), expected_timeout),
        (summary.get("worktree"), expected_worktree), (summary.get("branch"), expected_branch),
        (summary.get("base_commit"), expected_base_commit), (summary.get("allow"), list(expected_allow)),
        (manifest.get("base_commit"), expected_base_commit), (manifest.get("head"), expected_base_commit),
    )
    if any(actual != wanted for actual, wanted in expected):
        raise ArtifactError("execution artifacts conflict with approved execution metadata")
    unhealthy = (
        run.get("state") != "complete" or run.get("exit_code") != 0
        or run.get("failure_kind") is not None or run.get("termination") != "exited"
        or run.get("runtime_alive_at_finalize") is not False or type(run.get("survivors_terminated")) is not bool
        or summary.get("state") != "complete" or summary.get("exit_code") != 0
        or summary.get("failure_kind") is not None or summary.get("termination") != "exited"
        or summary.get("truncated") is not False or manifest.get("truncated") is not False
        or any((summary.get("problems"), summary.get("excluded"), summary.get("scope_violations"), manifest.get("excluded"), manifest.get("consistency_problems"), problems))
    )
    if unhealthy:
        raise ArtifactError("execution evidence is incomplete, unhealthy, or non-terminal")
    changed, files = summary.get("changed_files"), manifest.get("files")
    if not all(isinstance(item, dict) and isinstance(item.get("path"), str) for item in changed):
        raise ArtifactError("changed-file evidence is invalid")
    for item in changed:
        candidate = PurePosixPath(item["path"])
        if (
            candidate.is_absolute() or ".." in candidate.parts or str(candidate) != item["path"]
            or not any(item["path"] == allowed or item["path"].startswith(allowed + "/") for allowed in expected_allow)
        ):
            raise ArtifactError("changed-file evidence is outside approved writable paths")
    if not all(isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("sha256"), str) and len(item["sha256"]) == 64 and type(item.get("size")) is int for item in files):
        raise ArtifactError("candidate manifest entries are invalid")

    started_at, ended_at = _timestamp(run.get("started_at"), "started_at"), _timestamp(run.get("ended_at"), "ended_at")
    file_hashes = tuple(sorted((name, len(content), hashlib.sha256(content).hexdigest()) for name, content in contents.items()))
    manifest_hash = hashlib.sha256(contents["manifest.json"]).hexdigest()
    diff_hash = hashlib.sha256(contents["diff.patch"]).hexdigest()
    identity = json.dumps({
        "request_hash": request_hash, "attempt_id": attempt_id, "run_id": expected_run_id,
        "manifest_sha256": manifest_hash, "diff_sha256": diff_hash,
    }, sort_keys=True, separators=(",", ":")).encode()
    return ArtifactEvidence(
        expected_run_id, "complete", hashlib.sha256(identity).hexdigest(), manifest_hash,
        diff_hash, file_hashes, len(changed), 0, started_at, ended_at,
    )
