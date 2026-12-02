"""Server-owned repository and execution policy."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
from types import MappingProxyType
from typing import Mapping

from .errors import ValidationError

_REPOSITORY_ID = re.compile(r"^[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*$")


@dataclass(frozen=True, slots=True)
class RepositoryPolicy:
    """Maps client-visible names to absolute paths configured by the server owner."""

    _repositories: Mapping[str, str]
    allowed_writable_roots: tuple[str, ...]
    history_policy: str
    policy_version: str
    _history_branches: Mapping[str, str]

    @classmethod
    def create(
        cls,
        repositories: Mapping[str, str],
        *,
        allowed_writable_roots: tuple[str, ...] = ("docs", "src", "tests"),
        history_policy: str = "commit-reachable-from-configured-source-branch",
        policy_version: str = "v1",
        history_branches: Mapping[str, str] | None = None,
    ) -> "RepositoryPolicy":
        checked: dict[str, str] = {}
        for name, path_text in repositories.items():
            if not isinstance(name, str) or not _REPOSITORY_ID.fullmatch(name):
                raise ValidationError("policy contains an unsafe repository identifier")
            if not isinstance(path_text, str):
                raise ValidationError("policy repository paths must be strings")
            path = Path(path_text)
            if (
                not path.is_absolute()
                or ".." in path.parts
                or str(path) != path_text
                or any(character in path_text for character in ("\x00", "\n", "\r"))
            ):
                raise ValidationError("policy repository paths must be absolute and normalized")
            checked[name] = str(path)
        if not checked:
            raise ValidationError("at least one repository must be allowed")
        if (
            not allowed_writable_roots
            or not all(
                isinstance(item, str)
                and _REPOSITORY_ID.fullmatch(item)
                and item.casefold() != ".git"
                for item in allowed_writable_roots
            )
        ):
            raise ValidationError("policy writable roots are invalid")
        if not isinstance(history_policy, str) or history_policy != (
            "commit-reachable-from-configured-source-branch"
        ):
            raise ValidationError("unsupported committed-history policy")
        if not isinstance(policy_version, str) or not _REPOSITORY_ID.fullmatch(policy_version):
            raise ValidationError("policy version is invalid")
        branches = dict(history_branches or {name: "main" for name in checked})
        if set(branches) != set(checked) or not all(
            isinstance(value, str)
            and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._/-]{0,126}[A-Za-z0-9])?", value)
            and ".." not in value
            and not value.startswith("-")
            for value in branches.values()
        ):
            raise ValidationError("policy history branches are invalid")
        return cls(
            MappingProxyType(checked),
            tuple(sorted(set(allowed_writable_roots))),
            history_policy,
            policy_version,
            MappingProxyType(branches),
        )

    @property
    def repositories(self) -> Mapping[str, str]:
        return self._repositories

    def resolve(self, repository: str) -> str:
        try:
            return self._repositories[repository]
        except KeyError as exc:
            raise ValidationError("repository is not allowed") from exc

    def binding(self, repository: str) -> "PolicyBinding":
        path = self.resolve(repository)
        resolved_path = str(Path(path).resolve(strict=False))
        identity_metadata: dict[str, object] = {
            "repository": repository,
            "resolved_path": resolved_path,
        }
        try:
            metadata = Path(resolved_path).stat()
        except FileNotFoundError:
            # Offline policy construction may describe a not-yet-mounted path.
            # Production qualification requires it to exist before approval.
            pass
        else:
            identity_metadata.update({"device": metadata.st_dev, "inode": metadata.st_ino})
        identity_payload = json.dumps(
            identity_metadata,
            sort_keys=True,
            separators=(",", ":"),
        )
        policy_payload = json.dumps(
            {
                "allowed_writable_roots": self.allowed_writable_roots,
                "history_policy": self.history_policy,
                "policy_version": self.policy_version,
                "history_branch": self._history_branches[repository],
                "repository_identity": hashlib.sha256(identity_payload.encode()).hexdigest(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return PolicyBinding(
            repository_path=resolved_path,
            repository_identity=hashlib.sha256(identity_payload.encode()).hexdigest(),
            effective_policy_hash=hashlib.sha256(policy_payload.encode()).hexdigest(),
            history_policy=self.history_policy,
            history_branch=self._history_branches[repository],
        )

    def authorize_request_scope(self, writable_paths: tuple[str, ...]) -> None:
        for path in writable_paths:
            root = path.split("/", 1)[0]
            if root not in self.allowed_writable_roots:
                raise ValidationError("writable path is outside effective repository policy")


@dataclass(frozen=True, slots=True)
class PolicyBinding:
    repository_path: str
    repository_identity: str
    effective_policy_hash: str
    history_policy: str
    history_branch: str


class GitHistoryVerifier:
    """Read-only committed-history and linked-worktree verifier using fixed Git argv."""

    def __init__(self, *, home: str = "/root", timeout_seconds: int = 15) -> None:
        if not Path(home).is_absolute() or type(timeout_seconds) is not int or timeout_seconds < 1:
            raise ValidationError("Git verifier configuration is invalid")
        self.environment = {
            "HOME": home,
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        self.timeout_seconds = timeout_seconds

    def _git(self, repository: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "core.excludesFile=/dev/null", "-c", "core.attributesFile=/dev/null", "-C", repository, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
            env=self.environment,
            timeout=self.timeout_seconds,
            check=False,
        )

    def __call__(
        self, repository: str, commit: str, history_policy: str, history_branch: str
    ) -> bool:
        if history_policy != "commit-reachable-from-configured-source-branch":
            return False
        try:
            real = str(Path(repository).resolve(strict=True))
        except (OSError, RuntimeError):
            return False
        if real != repository or not Path(real).is_dir():
            return False
        branch_ref = f"refs/heads/{history_branch}"
        try:
            top = self._git(real, "rev-parse", "--show-toplevel")
            base = self._git(real, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
            branch = self._git(
                real, "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}"
            )
            ancestor = self._git(real, "merge-base", "--is-ancestor", commit, branch_ref)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return (
            top.returncode == 0
            and top.stdout.strip() == real
            and base.returncode == 0
            and base.stdout.strip() == commit
            and branch.returncode == 0
            and ancestor.returncode == 0
        )

    def verify_worktree(
        self,
        worktree: str,
        source_repository: str,
        expected_branch: str,
        expected_head: str,
    ) -> bool:
        try:
            real = str(Path(worktree).resolve(strict=True))
            common_expected = self._git(source_repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
            top = self._git(real, "rev-parse", "--show-toplevel")
            common = self._git(real, "rev-parse", "--path-format=absolute", "--git-common-dir")
            git_dir = self._git(real, "rev-parse", "--absolute-git-dir")
            branch = self._git(real, "symbolic-ref", "--short", "-q", "HEAD")
            head = self._git(real, "rev-parse", "HEAD")
            dirty = self._git(real, "status", "--porcelain")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return False
        return (
            real == worktree
            and all(item.returncode == 0 for item in (common_expected, top, common, git_dir, branch, head, dirty))
            and top.stdout.strip() == real
            and common.stdout.strip() == common_expected.stdout.strip()
            and git_dir.stdout.strip() != common.stdout.strip()
            and branch.stdout.strip() == expected_branch
            and head.stdout.strip() == expected_head
            and not dirty.stdout.strip()
        )
