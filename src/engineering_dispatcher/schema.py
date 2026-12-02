"""Strict request validation and stable request hashing."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
from types import MappingProxyType
from typing import Any, Mapping
from uuid import UUID

from .errors import ValidationError


REQUEST_VERSION = 1
MAX_REQUEST_BYTES = 96 * 1024
MAX_TASK_BYTES = 64 * 1024
MAX_WRITABLE_PATHS = 32
MAX_PATH_BYTES = 240
MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 7_200
SUPPORTED_EXECUTORS = frozenset({"codex-build"})

_FIELDS = frozenset(
    {
        "version",
        "request_id",
        "paperclip_issue_id",
        "repository",
        "base_sha",
        "task",
        "writable_paths",
        "executor",
        "timeout_seconds",
    }
)
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def _uuid(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a UUID string")
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValidationError(f"{field} must be a valid UUID") from exc
    if parsed.version is None or str(parsed) != value:
        raise ValidationError(f"{field} must be a canonical UUID")
    return value


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or len(value) > 80 or not _IDENTIFIER.fullmatch(value):
        raise ValidationError(f"{field} is not a safe identifier")
    return value


def _writable_path(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError("writable paths must be non-empty strings")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError("writable path is not valid UTF-8 text") from exc
    if (
        len(encoded) > MAX_PATH_BYTES
        or "\\" in value
        or ".." in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValidationError("writable path is unsafe or too long")
    path = PurePosixPath(value)
    if path.is_absolute() or value.startswith("/"):
        raise ValidationError("absolute writable paths are forbidden")
    parts = path.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValidationError("writable paths must be normalized and may not traverse")
    if any(part.casefold() == ".git" for part in parts):
        raise ValidationError("Git metadata may not be writable")
    normalized = str(path)
    if normalized != value or normalized.startswith("-"):
        raise ValidationError("writable paths must be normalized relative paths")
    return normalized


@dataclass(frozen=True, slots=True)
class EngineeringRequest:
    """A validated, immutable version-one execution request."""

    version: int
    request_id: str
    paperclip_issue_id: str
    repository: str
    base_sha: str
    task: str
    writable_paths: tuple[str, ...]
    executor: str
    timeout_seconds: int

    def canonical_dict(self) -> dict[str, object]:
        return {
            "base_sha": self.base_sha,
            "executor": self.executor,
            "paperclip_issue_id": self.paperclip_issue_id,
            "repository": self.repository,
            "request_id": self.request_id,
            "task": self.task,
            "timeout_seconds": self.timeout_seconds,
            "version": self.version,
            "writable_paths": list(self.writable_paths),
        }

    def canonical_json(self) -> str:
        return json.dumps(
            self.canonical_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    @property
    def request_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    @property
    def approval_binding(self) -> Mapping[str, object]:
        """Fields independently recorded in the trusted approval row."""
        return MappingProxyType(
            {
                "request_id": self.request_id,
                "request_hash": self.request_hash,
                "paperclip_issue_id": self.paperclip_issue_id,
                "repository": self.repository,
                "base_sha": self.base_sha,
                "executor": self.executor,
                "writable_paths": self.writable_paths,
                "timeout_seconds": self.timeout_seconds,
            }
        )


def validate_request(raw: Mapping[str, Any], allowed_repositories: Mapping[str, str]) -> EngineeringRequest:
    """Validate untrusted input; clients provide identifiers, never filesystem paths."""
    if not isinstance(raw, Mapping):
        raise ValidationError("request must be an object")
    keys = tuple(raw.keys())
    if not all(isinstance(key, str) for key in keys):
        raise ValidationError("request field names must be strings")
    unknown = set(keys) - _FIELDS
    missing = _FIELDS - set(keys)
    if unknown:
        raise ValidationError(f"unexpected request fields: {', '.join(sorted(unknown))}")
    if missing:
        raise ValidationError(f"missing request fields: {', '.join(sorted(missing))}")
    try:
        encoded_size = len(
            json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValidationError("request must contain JSON-compatible values") from exc
    if encoded_size > MAX_REQUEST_BYTES:
        raise ValidationError("request exceeds maximum encoded size")

    version = raw["version"]
    if type(version) is not int or version != REQUEST_VERSION:
        raise ValidationError(f"version must be {REQUEST_VERSION}")
    request_id = _uuid(raw["request_id"], "request_id")
    issue_id = _uuid(raw["paperclip_issue_id"], "paperclip_issue_id")
    repository = _identifier(raw["repository"], "repository")
    if repository not in allowed_repositories:
        raise ValidationError("repository is not allowed")
    base_sha = raw["base_sha"]
    if not isinstance(base_sha, str) or not _COMMIT.fullmatch(base_sha):
        raise ValidationError("base_sha must be a lowercase 40-character commit SHA")
    task = raw["task"]
    if not isinstance(task, str) or not task.strip() or "\x00" in task:
        raise ValidationError("task must be a non-empty string")
    try:
        task_size = len(task.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValidationError("task must be valid UTF-8 text") from exc
    if task_size > MAX_TASK_BYTES:
        raise ValidationError("task exceeds maximum size")
    executor = raw["executor"]
    if not isinstance(executor, str) or executor not in SUPPORTED_EXECUTORS:
        raise ValidationError("unsupported executor")
    timeout = raw["timeout_seconds"]
    if type(timeout) is not int or not MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS:
        raise ValidationError(
            f"timeout_seconds must be an integer from {MIN_TIMEOUT_SECONDS} to {MAX_TIMEOUT_SECONDS}"
        )
    paths = raw["writable_paths"]
    if not isinstance(paths, list) or not paths or len(paths) > MAX_WRITABLE_PATHS:
        raise ValidationError(f"writable_paths must contain 1 to {MAX_WRITABLE_PATHS} items")
    validated_paths = tuple(_writable_path(item) for item in paths)
    if len(set(validated_paths)) != len(validated_paths):
        raise ValidationError("writable_paths may not contain duplicates")

    # Scope is a set for authorization purposes. Sorting ensures equivalent scope
    # produces one deterministic request hash regardless of client ordering.
    normalized_paths = tuple(sorted(validated_paths))
    return EngineeringRequest(
        version=version,
        request_id=request_id,
        paperclip_issue_id=issue_id,
        repository=repository,
        base_sha=base_sha,
        task=task,
        writable_paths=normalized_paths,
        executor=executor,
        timeout_seconds=timeout,
    )
