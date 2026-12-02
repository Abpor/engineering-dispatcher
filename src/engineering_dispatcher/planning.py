"""Pure command planning for the source-qualified Codex Build interface."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from uuid import UUID

from .errors import ValidationError
from .schema import EngineeringRequest


CODEX_BUILD_NEW = "/usr/local/bin/codex-build-new"
CODEX_BUILD = "/usr/local/bin/codex-build"
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?$")


@dataclass(frozen=True, slots=True)
class CommandPlan:
    """An argv plan. It is deliberately not executable and never a shell string."""

    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.argv or not all(isinstance(item, str) and item for item in self.argv):
            raise ValidationError("command plan arguments must be non-empty strings")


def execution_slug(job_id: str) -> str:
    try:
        parsed = UUID(job_id)
    except (ValueError, AttributeError) as exc:
        raise ValidationError("job identity is invalid") from exc
    return f"broker-{parsed.hex}"


def worktree_name(repository_path: str, slug: str) -> str:
    repository_name = re.sub(
        r"[^a-z0-9-]+", "-", PurePosixPath(repository_path).name.lower()
    ).strip("-") or "repo"
    if not _SLUG.fullmatch(slug):
        raise ValidationError("execution slug is invalid")
    return f"{repository_name}-{slug}"


def prepare_plan(request: EngineeringRequest, repository_path: str, job_id: str) -> CommandPlan:
    if not isinstance(repository_path, str):
        raise ValidationError("resolved repository path must be an absolute string")
    repository = PurePosixPath(repository_path)
    if (
        not repository.is_absolute()
        or ".." in repository.parts
        or str(repository) != repository_path
        or any(character in repository_path for character in ("\x00", "\n", "\r"))
    ):
        raise ValidationError("resolved repository path must be absolute")
    name = execution_slug(job_id)
    return CommandPlan(
        (
            CODEX_BUILD_NEW,
            "--repo",
            repository_path,
            "--name",
            name,
            "--base",
            request.base_sha,
            "--strict",
            "--json",
        )
    )


def implementation_plan(
    request: EngineeringRequest, worktree_path: str, task_file: str, output_dir: str
) -> CommandPlan:
    for value, label in (
        (worktree_path, "worktree"),
        (task_file, "task file"),
        (output_dir, "output directory"),
    ):
        path = PurePosixPath(value) if isinstance(value, str) else PurePosixPath(".")
        if (
            not isinstance(value, str)
            or not path.is_absolute()
            or ".." in path.parts
            or str(path) != value
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValidationError(f"validated {label} path is invalid")
    args: list[str] = [
        CODEX_BUILD,
        "--worktree",
        worktree_path,
        "--task-file",
        task_file,
        "--out",
        output_dir,
    ]
    for allowed_path in request.writable_paths:
        args.extend(("--allow", allowed_path))
    args.extend(("--timeout", str(request.timeout_seconds)))
    return CommandPlan(tuple(args))


def status_plan(run_id: str) -> CommandPlan:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValidationError("run identity is invalid")
    return CommandPlan((CODEX_BUILD, "status", "--run", run_id, "--json"))


def worktree_status_plan(worktree_path: str) -> CommandPlan:
    path = PurePosixPath(worktree_path) if isinstance(worktree_path, str) else PurePosixPath(".")
    if (
        not isinstance(worktree_path, str)
        or not path.is_absolute()
        or ".." in path.parts
        or str(path) != worktree_path
        or any(ord(character) < 32 or ord(character) == 127 for character in worktree_path)
    ):
        raise ValidationError("worktree path is invalid")
    return CommandPlan((CODEX_BUILD, "status", "--worktree", worktree_path, "--json"))


def resume_plan(run_id: str) -> CommandPlan:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValidationError("run identity is invalid")
    return CommandPlan((CODEX_BUILD, "resume", "--run", run_id))
