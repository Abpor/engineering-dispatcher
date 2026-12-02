"""Bounded public result and audit serialization."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Mapping

from .errors import ValidationError
from .state import FailureClassification


MAX_RESULT_BYTES = 16 * 1024
MAX_AUDIT_EVENTS = 100
MAX_AUDIT_DETAIL_BYTES = 2 * 1024
MAX_AUDIT_BYTES = 64 * 1024
_AUDIT_FIELDS = frozenset(
    {"sequence", "event_type", "from_state", "to_state", "actor", "detail", "created_at"}
)
_AUDIT_DETAIL_FIELDS = frozenset(
    {
        "request_hash",
        "attempt_id",
        "intent_id",
        "provider_status",
        "passed",
        "candidate_evidence_id",
        "artifact_manifest_sha256",
        "accepted",
        "execution_started",
    }
)
_RETRY_FIELDS = frozenset({"retryable", "retry_after_seconds", "retry_after_at", "reason"})


@dataclass(frozen=True, slots=True)
class JobReport:
    job_id: str
    paperclip_issue_id: str
    request_hash: str
    executor: str
    repository: str
    base_sha: str
    execution_state: str
    failure_classification: str | None
    retry_metadata: Mapping[str, Any] | None
    run_id: str | None
    worktree_ref: str | None
    verification_status: str
    human_review_status: str

    def to_dict(self) -> dict[str, Any]:
        if self.failure_classification is not None:
            try:
                FailureClassification(self.failure_classification)
            except ValueError as exc:
                raise ValidationError("failure classification is not allowlisted") from exc
        retry = None
        if self.retry_metadata is not None:
            if set(self.retry_metadata) != _RETRY_FIELDS:
                raise ValidationError("retry result fields are not allowlisted")
            reason = self.retry_metadata["reason"]
            if reason not in {None, "provider_usage_limit", "harness_backoff"}:
                raise ValidationError("retry result reason is not allowlisted")
            if type(self.retry_metadata["retryable"]) is not bool:
                raise ValidationError("retryable result value is invalid")
            delay = self.retry_metadata["retry_after_seconds"]
            if delay is not None:
                raise ValidationError("retry delay is not in the qualified harness contract")
            retry_at = self.retry_metadata["retry_after_at"]
            if retry_at is not None and (not isinstance(retry_at, str) or len(retry_at) > 64):
                raise ValidationError("retry timestamp is invalid")
            retry = {key: self.retry_metadata[key] for key in sorted(_RETRY_FIELDS)}
        return {
            "job_id": self.job_id,
            "paperclip_issue_id": self.paperclip_issue_id,
            "request_hash": self.request_hash,
            "executor": self.executor,
            "repository": self.repository,
            "base_sha": self.base_sha,
            "execution_state": self.execution_state,
            "failure_classification": self.failure_classification,
            "retry_metadata": retry,
            "run_id": self.run_id,
            "worktree_ref": self.worktree_ref,
            "verification_status": self.verification_status,
            "human_review_status": self.human_review_status,
        }

    def to_json(self) -> str:
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
            raise ValidationError("result exceeds serialization limit")
        return encoded


def bounded_audit(events: list[Mapping[str, Any]], limit: int = MAX_AUDIT_EVENTS) -> str:
    if type(limit) is not int or not 1 <= limit <= MAX_AUDIT_EVENTS:
        raise ValidationError("audit limit is out of range")
    bounded: list[dict[str, Any]] = []
    for event in events[:limit]:
        if set(event) != _AUDIT_FIELDS:
            raise ValidationError("audit event contains non-allowlisted fields")
        item = {key: event[key] for key in _AUDIT_FIELDS}
        detail = item["detail"]
        if not isinstance(detail, Mapping) or set(detail) - _AUDIT_DETAIL_FIELDS:
            raise ValidationError("audit detail contains non-allowlisted fields")
        encoded_detail = json.dumps(detail, sort_keys=True, separators=(",", ":"))
        if len(encoded_detail.encode("utf-8")) > MAX_AUDIT_DETAIL_BYTES:
            item["detail"] = {"detail_omitted": True}
        bounded.append(item)
    encoded = json.dumps(bounded, sort_keys=True, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_AUDIT_BYTES:
        raise ValidationError("aggregate audit output exceeds limit")
    return encoded
