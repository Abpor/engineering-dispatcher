"""Trusted, disabled-by-default adapter for the installed Codex Build harness."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import selectors
import stat
import subprocess
import time
from types import MappingProxyType
from typing import Callable, Mapping, Protocol
from uuid import UUID

from .artifacts import collect_artifacts, load_run_metadata
from .errors import (
    AdapterTimeoutError,
    AmbiguousExecutionError,
    ArtifactError,
    ExecutorCommandError,
    ExecutorDisabledError,
    ExecutorOutputLimitError,
    ValidationError,
)
from .executor import ExecutionOutcome, LaunchIntent
from .planning import CommandPlan, execution_slug, implementation_plan, prepare_plan, status_plan, worktree_name
from .policy import GitHistoryVerifier
from .schema import EngineeringRequest
from .state import ProviderStatus

MAX_COMMAND_OUTPUT_BYTES = 256 * 1024
PREPARE_TIMEOUT_SECONDS = 120
STATUS_TIMEOUT_SECONDS = 30
ADAPTER_FINALIZATION_GRACE_SECONDS = 90
_PREPARATION_FIELDS = frozenset({
    "worktree", "branch", "base_commit", "base_ref", "source_repo", "source_branch",
    "task_file", "filesystem", "source_dirty", "source_dirty_paths", "next",
})
_STATUS_REQUIRED = frozenset({
    "run_id", "state", "failure_kind", "termination", "retry_after", "thread_id",
    "worktree", "branch", "base_commit", "head", "current_head", "parent_run",
    "lock_held", "wrapper_pid_alive", "child_pid_alive", "pgid_alive", "unit_active",
    "unit_state", "drift", "verdict", "resumable", "resume_blockers",
})
_STATUS_KNOWN = _STATUS_REQUIRED | frozenset({"legacy", "isolation"})


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class CommandRunner(Protocol):
    def run(self, argv: tuple[str, ...], *, env: Mapping[str, str], timeout_seconds: int, max_output_bytes: int) -> CommandResult: ...


class WorktreeVerifier(Protocol):
    def verify_worktree(self, worktree: str, source_repository: str, expected_branch: str, expected_head: str) -> bool: ...


class SubprocessRunner:
    """Bounded process runner; killing the wrapper is never treated as child termination."""

    def run(self, argv: tuple[str, ...], *, env: Mapping[str, str], timeout_seconds: int, max_output_bytes: int) -> CommandResult:
        process = subprocess.Popen(
            list(argv), shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=dict(env), close_fds=True,
        )
        assert process.stdout is not None and process.stderr is not None
        streams = selectors.DefaultSelector()
        streams.register(process.stdout, selectors.EVENT_READ, "stdout")
        streams.register(process.stderr, selectors.EVENT_READ, "stderr")
        captured: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
        total, deadline = 0, time.monotonic() + timeout_seconds
        try:
            while streams.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    process.kill()
                    process.wait(timeout=10)
                    raise AdapterTimeoutError("adapter deadline expired after process creation")
                for key, _ in streams.select(remaining):
                    chunk = os.read(key.fileobj.fileno(), 64 * 1024)
                    if not chunk:
                        streams.unregister(key.fileobj)
                        continue
                    total += len(chunk)
                    if total > max_output_bytes:
                        process.kill()
                        process.wait(timeout=10)
                        raise ExecutorOutputLimitError("executor output exceeded the configured bound")
                    captured[key.data].append(chunk)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                process.kill()
                process.wait(timeout=10)
                raise AdapterTimeoutError("adapter deadline expired after process creation")
            returncode = process.wait(timeout=remaining)
        finally:
            streams.close()
            process.stdout.close()
            process.stderr.close()
        return CommandResult(returncode, b"".join(captured["stdout"]), b"".join(captured["stderr"]))


def _absolute_normal_path(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{label} must be a configured absolute path")
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or str(path) != value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValidationError(f"{label} must be a configured absolute normalized path")
    return value


@dataclass(frozen=True, slots=True)
class CodexBuildConfig:
    worktree_root: str
    task_root: str
    output_root: str
    enabled: bool = False
    owner_uid: int = field(default_factory=os.getuid)
    filesystem: str = "zfs"
    environment: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
        "HOME": "/root", "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
    }))

    def __post_init__(self) -> None:
        for value, label in ((self.worktree_root, "worktree root"), (self.task_root, "task root"), (self.output_root, "output root")):
            _absolute_normal_path(value, label)
            if str(Path(value).resolve(strict=False)) != value:
                raise ValidationError(f"{label} must be a canonical non-symlink destination")
        if type(self.enabled) is not bool or type(self.owner_uid) is not int or self.owner_uid < 0:
            raise ValidationError("executor enablement or owner identity is invalid")
        if not isinstance(self.filesystem, str) or not self.filesystem or len(self.filesystem) > 64:
            raise ValidationError("expected filesystem identity is invalid")
        if set(self.environment) != {"HOME", "PATH", "LANG"} or self.environment.get("HOME") != "/root" or self.environment.get("PATH") != "/usr/local/bin:/usr/bin:/bin" or self.environment.get("LANG") != "C.UTF-8":
            raise ValidationError("executor environment must match the qualified trusted environment")
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))


@dataclass(frozen=True, slots=True)
class PreparationExpectation:
    repository_path: str
    base_commit: str
    base_ref: str
    source_branch: str
    branch: str
    slug: str
    task_sha256: str


@dataclass(frozen=True, slots=True)
class ValidatedPreparation:
    worktree: str
    branch: str
    base_commit: str
    base_ref: str
    source_repo: str
    source_branch: str
    task_file: str
    filesystem: str
    task_sha256: str


@dataclass(frozen=True, slots=True)
class ReservedRun:
    run_id: str
    output_dir: str


def preparation_expectation(request: EngineeringRequest, repository_path: str, job_id: str, *, source_branch: str, branch: str | None = None, base_ref: str | None = None) -> PreparationExpectation:
    slug = execution_slug(job_id)
    return PreparationExpectation(
        _absolute_normal_path(repository_path, "repository path"), request.base_sha,
        request.base_sha if base_ref is None else base_ref, source_branch,
        branch or f"codex/{slug}", slug,
        hashlib.sha256(request.task.encode("utf-8")).hexdigest(),
    )


def _decode_object(raw: bytes, maximum: int, label: str) -> dict[str, object]:
    if len(raw) > maximum:
        raise ValidationError(f"{label} output exceeds its size limit")
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValidationError(f"{label} output is not valid UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise ValidationError(f"{label} output must be a JSON object")
    return document


def _inside_root(path_text: object, root_text: str, expected_name: str, label: str) -> Path:
    if not isinstance(path_text, str):
        raise ValidationError(f"prepared {label} is invalid")
    _absolute_normal_path(path_text, label)
    path = Path(path_text)
    if path.parent != Path(root_text) or path.name != expected_name:
        raise ValidationError(f"prepared {label} is outside its trusted root")
    return path


def _owned_type(path: Path, owner_uid: int, *, directory: bool, label: str, links: int | None = None) -> os.stat_result:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise ValidationError(f"prepared {label} does not exist") from exc
    valid = stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)
    if not valid or stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != owner_uid or (links is not None and metadata.st_nlink != links):
        raise ValidationError(f"prepared {label} has unexpected type, ownership, or links")
    return metadata


def _install_task(task_file: Path, task_root: str, approved: bytes, owner_uid: int) -> str:
    root_fd: int | None = None
    fd: int | None = None
    try:
        root_fd = os.open(task_root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        root_metadata = os.fstat(root_fd)
        if not stat.S_ISDIR(root_metadata.st_mode) or root_metadata.st_uid != owner_uid:
            raise ValidationError("task root has unexpected type or ownership")
        fd = os.open(task_file.name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), dir_fd=root_fd)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != owner_uid or metadata.st_nlink != 1 or metadata.st_size > 128 * 1024:
            raise ValidationError("generated task skeleton has unsafe metadata")
        skeleton = os.read(fd, metadata.st_size + 1)
        if not skeleton.startswith(b"# Codex Build task:"):
            raise ValidationError("generated task file is not the expected skeleton")
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        view = memoryview(approved)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fchmod(fd, 0o600)
        os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        installed = os.read(fd, len(approved) + 1)
        after = os.fstat(fd)
        if installed != approved or stat.S_IMODE(after.st_mode) != 0o600 or after.st_uid != owner_uid or after.st_nlink != 1:
            raise ValidationError("approved task installation could not be verified")
    except ValidationError:
        raise
    except OSError as exc:
        raise ValidationError("generated task skeleton could not be safely opened") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if root_fd is not None:
            os.close(root_fd)
    return hashlib.sha256(installed).hexdigest()


def validate_preparation_output(raw: bytes, expectation: PreparationExpectation, config: CodexBuildConfig, approved_task: str, worktree_verifier: WorktreeVerifier) -> ValidatedPreparation:
    document = _decode_object(raw, MAX_COMMAND_OUTPUT_BYTES, "preparation")
    if set(document) != _PREPARATION_FIELDS:
        raise ValidationError("preparation output fields do not match the installed contract")
    if not isinstance(document["source_dirty_paths"], list) or not all(isinstance(x, str) for x in document["source_dirty_paths"]) or not isinstance(document["next"], str):
        raise ValidationError("preparation extra fields have invalid types")
    expected = {
        "source_repo": expectation.repository_path, "base_commit": expectation.base_commit,
        "base_ref": expectation.base_commit, "source_branch": expectation.source_branch,
        "branch": expectation.branch, "filesystem": config.filesystem,
    }
    if document["source_dirty"] is not False or document["source_dirty_paths"] != [] or any(document.get(k) != v for k, v in expected.items()):
        raise ValidationError("preparation output does not match the approved repository policy")
    prepared_name = worktree_name(expectation.repository_path, expectation.slug)
    worktree = _inside_root(document["worktree"], config.worktree_root, prepared_name, "worktree")
    task_file = _inside_root(document["task_file"], config.task_root, f"{prepared_name}.md", "task file")
    _owned_type(worktree, config.owner_uid, directory=True, label="worktree")
    _owned_type(task_file, config.owner_uid, directory=False, label="task file", links=1)
    digest = _install_task(task_file, config.task_root, approved_task.encode("utf-8"), config.owner_uid)
    if digest != expectation.task_sha256:
        raise ValidationError("installed task does not match the approved bytes")
    if not worktree_verifier.verify_worktree(str(worktree), expectation.repository_path, expectation.branch, expectation.base_commit):
        raise ValidationError("prepared linked worktree identity, branch, HEAD, or cleanliness is invalid")
    return ValidatedPreparation(str(worktree), expectation.branch, expectation.base_commit, expectation.base_commit, expectation.repository_path, expectation.source_branch, str(task_file), config.filesystem, digest)


def _iso_timestamp(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValidationError("retry timing is invalid")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("retry timing is invalid") from exc
    return value


class CodexBuildAdapter:
    identifier = "codex-build"

    def __init__(self, config: CodexBuildConfig, runner: CommandRunner | None = None, *, worktree_verifier: WorktreeVerifier | None = None, authorization_gate: Callable[[LaunchIntent], None] | None = None) -> None:
        self.config = config
        self.runner = runner or SubprocessRunner()
        self.worktree_verifier = worktree_verifier or GitHistoryVerifier(home=config.environment["HOME"])
        self.authorization_gate = authorization_gate

    def _enabled(self) -> None:
        if not self.config.enabled:
            raise ExecutorDisabledError("Codex Build execution is disabled by trusted local policy")

    def _run(self, plan: CommandPlan, timeout: int) -> CommandResult:
        result = self.runner.run(plan.argv, env=self.config.environment, timeout_seconds=timeout, max_output_bytes=MAX_COMMAND_OUTPUT_BYTES)
        if len(result.stdout) + len(result.stderr) > MAX_COMMAND_OUTPUT_BYTES:
            raise ExecutorOutputLimitError("executor output exceeded the configured bound")
        return result

    def prepare(self, request: EngineeringRequest, job_id: str, expectation: PreparationExpectation) -> ValidatedPreparation:
        self._enabled()
        if expectation.base_commit != request.base_sha or expectation.base_ref != request.base_sha or expectation.task_sha256 != hashlib.sha256(request.task.encode()).hexdigest() or expectation.slug != execution_slug(job_id):
            raise ValidationError("preparation expectation does not bind the approved request")
        try:
            result = self._run(prepare_plan(request, expectation.repository_path, job_id), PREPARE_TIMEOUT_SECONDS)
        except (OSError, AdapterTimeoutError, ExecutorOutputLimitError) as exc:
            raise ExecutorCommandError("Codex Build preparation failed before implementation launch") from exc
        if result.returncode != 0:
            raise ExecutorCommandError("Codex Build preparation command failed; partial preparation is retained for owner reconciliation")
        return validate_preparation_output(result.stdout, expectation, self.config, request.task, self.worktree_verifier)

    def reserve_run(self, attempt_id: str) -> ReservedRun:
        self._enabled()
        try:
            attempt = UUID(attempt_id)
        except (ValueError, AttributeError) as exc:
            raise ValidationError("attempt identity is invalid") from exc
        run_id = f"broker-{attempt.hex}"
        root = Path(self.config.output_root)
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            metadata = os.fstat(root_fd)
            if metadata.st_uid != self.config.owner_uid:
                raise ValidationError("run root has unexpected ownership")
            os.mkdir(run_id, 0o700, dir_fd=root_fd)
            os.fsync(root_fd)
        except FileExistsError as exc:
            raise ValidationError("reserved output identity already exists and cannot be reused") from exc
        except OSError as exc:
            raise ValidationError("run output identity could not be exclusively reserved") from exc
        finally:
            if "root_fd" in locals():
                os.close(root_fd)
        output = root / run_id
        _owned_type(output, self.config.owner_uid, directory=True, label="reserved run directory")
        return ReservedRun(run_id, str(output))

    def _validate_binding(self, request: EngineeringRequest, preparation: ValidatedPreparation, intent: LaunchIntent) -> None:
        if intent.worktree_ref != preparation.worktree or intent.run_id is None or intent.output_dir != str(Path(self.config.output_root) / intent.run_id):
            raise ValidationError("durable launch intent does not bind the prepared worktree and run")
        if preparation.base_commit != request.base_sha or preparation.task_sha256 != hashlib.sha256(request.task.encode()).hexdigest():
            raise ValidationError("prepared execution no longer binds the approved request")
        try:
            fd = os.open(preparation.task_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            metadata = os.fstat(fd)
            content = os.read(fd, len(request.task.encode("utf-8")) + 1)
        except OSError as exc:
            raise ValidationError("installed task could not be revalidated before launch") from exc
        finally:
            if "fd" in locals():
                os.close(fd)
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != self.config.owner_uid
            or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600
            or content != request.task.encode("utf-8")
            or hashlib.sha256(content).hexdigest() != preparation.task_sha256
        ):
            raise ValidationError("installed task changed before launch")
        if not self.worktree_verifier.verify_worktree(preparation.worktree, preparation.source_repo, preparation.branch, preparation.base_commit):
            raise ValidationError("prepared worktree changed before launch")
        output = Path(intent.output_dir)
        metadata = _owned_type(output, self.config.owner_uid, directory=True, label="reserved run directory")
        if stat.S_IMODE(metadata.st_mode) != 0o700 or any(output.iterdir()):
            raise ValidationError("reserved run directory was reused or modified before launch")

    def _parse_status(self, raw: bytes, request: EngineeringRequest, preparation: ValidatedPreparation, intent: LaunchIntent) -> ExecutionOutcome:
        document = _decode_object(raw, MAX_COMMAND_OUTPUT_BYTES, "status")
        if not _STATUS_REQUIRED.issubset(document) or set(document) - _STATUS_KNOWN:
            raise ValidationError("status evidence does not match the installed contract")
        if intent.run_id is None or intent.output_dir is None:
            raise ValidationError("status expectation has no reserved run")
        run = load_run_metadata(intent.output_dir, intent.run_id, owner_uid=self.config.owner_uid, trusted_root=self.config.output_root)
        bindings = (
            (document.get("run_id"), intent.run_id), (document.get("worktree"), preparation.worktree),
            (document.get("branch"), preparation.branch), (document.get("base_commit"), request.base_sha),
            (run.get("run_id"), intent.run_id), (run.get("worktree"), preparation.worktree),
            (run.get("branch"), preparation.branch), (run.get("base_commit"), request.base_sha),
            (run.get("start_head"), request.base_sha), (run.get("task_sha256"), preparation.task_sha256),
            (run.get("allow"), list(request.writable_paths)), (run.get("timeout"), request.timeout_seconds),
            (document.get("head"), request.base_sha), (document.get("current_head"), request.base_sha),
        )
        if any(actual != expected for actual, expected in bindings):
            raise ValidationError("status or run metadata conflicts with the approved execution")
        for field in ("lock_held", "wrapper_pid_alive", "child_pid_alive", "pgid_alive", "unit_active"):
            if type(document.get(field)) is not bool:
                raise ValidationError("status activity evidence has invalid types")
        if not isinstance(document.get("drift"), list) or not isinstance(document.get("resume_blockers"), list):
            raise ValidationError("status collections are invalid")
        state, verdict = document.get("state"), document.get("verdict")
        if run.get("state") != state:
            raise ValidationError("status state conflicts with durable run metadata")
        active = any(document[field] for field in ("lock_held", "wrapper_pid_alive", "child_pid_alive", "pgid_alive", "unit_active"))
        known_inactive = not active and document.get("unit_state") in {"inactive", "dead", "failed"}
        if state == "running":
            if active and verdict == "running":
                return ExecutionOutcome(ProviderStatus.RUNNING, intent.run_id, preparation.worktree)
            if known_inactive and verdict == "interrupted":
                return ExecutionOutcome(ProviderStatus.INTERRUPTED, intent.run_id, preparation.worktree)
            raise AmbiguousExecutionError("running metadata has neither a known active nor known inactive execution identity")
        if not known_inactive or document["drift"]:
            raise AmbiguousExecutionError("terminal state lacks proof that all execution identities and the worktree lock are inactive")
        if (
            run.get("runtime_alive_at_finalize") is not False
            or type(run.get("survivors_terminated")) is not bool
            or not isinstance(run.get("ended_at"), str)
            or run.get("termination") not in {"exited", "timeout", "terminated", "killed", "interrupted"}
        ):
            raise AmbiguousExecutionError("durable run metadata lacks finalization evidence")
        mapping = {
            "usage_limit": ProviderStatus.USAGE_LIMIT, "timeout": ProviderStatus.TIMEOUT,
            "interrupted": ProviderStatus.INTERRUPTED, "failed": ProviderStatus.FAILED,
        }
        if state == "complete":
            if verdict != "complete" or document.get("termination") != "exited" or document.get("failure_kind") is not None:
                raise AmbiguousExecutionError("complete state conflicts with terminal status evidence")
            evidence = collect_artifacts(
                intent.output_dir, intent.run_id, request_hash=request.request_hash,
                attempt_id=intent.attempt_id, expected_worktree=preparation.worktree,
                expected_branch=preparation.branch, expected_base_commit=request.base_sha,
                expected_task_sha256=preparation.task_sha256, expected_allow=request.writable_paths,
                expected_timeout=request.timeout_seconds, owner_uid=self.config.owner_uid,
                trusted_root=self.config.output_root,
            )
            return ExecutionOutcome(ProviderStatus.COMPLETE, intent.run_id, preparation.worktree, candidate_evidence_id=evidence.candidate_evidence_id)
        if state not in mapping or verdict not in {state, "interrupted"}:
            raise ValidationError("status evidence contains an unsupported or conflicting state")
        return ExecutionOutcome(mapping[state], intent.run_id, preparation.worktree, retry_after_at=_iso_timestamp(document.get("retry_after")) if state == "usage_limit" else None)

    def _status(self, request: EngineeringRequest, preparation: ValidatedPreparation, intent: LaunchIntent) -> ExecutionOutcome:
        assert intent.run_id is not None
        result = self._run(status_plan(intent.run_id), STATUS_TIMEOUT_SECONDS)
        if result.returncode != 0:
            raise AmbiguousExecutionError("reserved run status is unavailable")
        return self._parse_status(result.stdout, request, preparation, intent)

    def launch(self, request: EngineeringRequest, preparation: ValidatedPreparation, intent: LaunchIntent) -> ExecutionOutcome:
        self._enabled()
        self._validate_binding(request, preparation, intent)
        if self.authorization_gate is None:
            raise ValidationError("production adapter has no registry authorization gate")
        self.authorization_gate(intent)
        plan = implementation_plan(request, preparation.worktree, preparation.task_file, intent.output_dir or "")
        try:
            result = self._run(plan, request.timeout_seconds + ADAPTER_FINALIZATION_GRACE_SECONDS)
        except OSError as exc:
            raise ExecutorCommandError("executor failed before process creation") from exc
        except (AdapterTimeoutError, ExecutorOutputLimitError) as failure:
            try:
                return self._status(request, preparation, intent)
            except (ArtifactError, ExecutorCommandError, ValidationError, AmbiguousExecutionError, AdapterTimeoutError, ExecutorOutputLimitError, OSError):
                kind = "adapter timeout" if isinstance(failure, AdapterTimeoutError) else "output-limit failure"
                raise AmbiguousExecutionError(f"post-launch {kind} requires reconciliation") from failure
        if result.returncode != 0:
            try:
                return self._status(request, preparation, intent)
            except (ArtifactError, ExecutorCommandError, ValidationError, AmbiguousExecutionError, AdapterTimeoutError, ExecutorOutputLimitError, OSError) as exc:
                raise AmbiguousExecutionError("nonzero executor exit has insufficient reconciled evidence") from exc
        try:
            return self._status(request, preparation, intent)
        except (ArtifactError, ExecutorCommandError, ValidationError, AdapterTimeoutError, ExecutorOutputLimitError, OSError) as exc:
            raise AmbiguousExecutionError("launch returned but terminal evidence is unavailable") from exc

    def status_by_run(self, request: EngineeringRequest, preparation: ValidatedPreparation, intent: LaunchIntent) -> ExecutionOutcome:
        self._enabled()
        return self._status(request, preparation, intent)
