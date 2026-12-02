"""Transactional SQLite job, approval, attempt, and event registry."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Iterator
from uuid import uuid4

from .errors import (
    ApprovalError,
    ClaimError,
    ConflictError,
    NotFoundError,
    StateTransitionError,
    ValidationError,
)
from .executor import ExecutionOutcome, LaunchIntent
from .planning import status_plan
from .policy import RepositoryPolicy
from .results import JobReport
from .schema import EngineeringRequest, validate_request
from .state import (
    AttemptPhase,
    FailureClassification,
    JobState,
    ProviderStatus,
    require_transition,
    translate_provider_status,
)


_ACTOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
_REFERENCE = re.compile(r"^[A-Za-z0-9/_.-]{1,512}$")
_MAX_EVENT_DETAIL_BYTES = 4 * 1024
_EVIDENCE_ID = re.compile(r"^[0-9a-f]{64}$")

HistoryVerifier = Callable[[str, str, str, str], bool]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    job_id: str
    created: bool
    state: JobState
    request_hash: str


@dataclass(frozen=True, slots=True)
class ExecutionClaim:
    job_id: str
    attempt_id: str
    claimant: str
    request: EngineeringRequest
    repository_path: str


@dataclass(frozen=True, slots=True)
class VerificationEvidence:
    attempt_id: str
    candidate_evidence_id: str
    artifact_manifest_sha256: str
    passed: bool


class JobRegistry:
    """Opens short-lived connections so correctness rests on SQLite, not local locks."""

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = str(database_path)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        states = ",".join(f"'{state.value}'" for state in JobState)
        with self._connect() as connection:
            connection.executescript(
                f"""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    external_request_id TEXT NOT NULL UNIQUE,
                    paperclip_issue_id TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    executor TEXT NOT NULL,
                    timeout_seconds INTEGER NOT NULL,
                    writable_paths_json TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ({states})),
                    failure_classification TEXT,
                    retry_metadata_json TEXT,
                    run_id TEXT,
                    worktree_ref TEXT,
                    verification_status TEXT NOT NULL,
                    human_review_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    request_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    paperclip_issue_id TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    executor TEXT NOT NULL,
                    writable_paths_json TEXT NOT NULL,
                    timeout_seconds INTEGER NOT NULL,
                    repository_path TEXT NOT NULL,
                    repository_identity TEXT NOT NULL,
                    effective_policy_hash TEXT NOT NULL,
                    history_policy TEXT NOT NULL,
                    history_branch TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    approved_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    claimant TEXT NOT NULL,
                    provider_status TEXT,
                    run_id TEXT,
                    worktree_ref TEXT,
                    attempt_phase TEXT NOT NULL,
                    launch_intent_id TEXT UNIQUE,
                    launch_session_sha256 TEXT,
                    launch_authorized_at TEXT,
                    parent_attempt_id TEXT REFERENCES attempts(attempt_id),
                    candidate_evidence_id TEXT,
                    terminal_outcome_json TEXT,
                    claimed_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_attempt_per_job
                    ON attempts(job_id) WHERE finished_at IS NULL;

                CREATE TABLE IF NOT EXISTS verifications (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
                    candidate_evidence_id TEXT NOT NULL,
                    artifact_manifest_sha256 TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    verifier TEXT NOT NULL,
                    verified_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS human_reviews (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    accepted INTEGER NOT NULL,
                    reviewer TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(job_id, sequence)
                );
                CREATE TRIGGER IF NOT EXISTS events_are_append_only_update
                    BEFORE UPDATE ON events BEGIN
                        SELECT RAISE(ABORT, 'events are append-only');
                    END;
                CREATE TRIGGER IF NOT EXISTS events_are_append_only_delete
                    BEFORE DELETE ON events BEGIN
                        SELECT RAISE(ABORT, 'events are append-only');
                    END;
                """
            )
            approval_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(approvals)")
            }
            if "history_branch" not in approval_columns:
                connection.execute("ALTER TABLE approvals ADD COLUMN history_branch TEXT")
            attempt_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(attempts)")
            }
            if "launch_session_sha256" not in attempt_columns:
                connection.execute("ALTER TABLE attempts ADD COLUMN launch_session_sha256 TEXT")
            if "launch_authorized_at" not in attempt_columns:
                connection.execute("ALTER TABLE attempts ADD COLUMN launch_authorized_at TEXT")

    @staticmethod
    def _validate_actor(actor: str, field: str) -> None:
        if not isinstance(actor, str) or not _ACTOR.fullmatch(actor):
            raise ValidationError(f"{field} is invalid")

    @staticmethod
    def _bounded_detail(detail: dict[str, Any] | None) -> str:
        encoded = _json(detail or {})
        if len(encoded.encode("utf-8")) > _MAX_EVENT_DETAIL_BYTES:
            raise ValidationError("event detail exceeds limit")
        return encoded

    def _append_event(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        event_type: str,
        from_state: JobState | None,
        to_state: JobState,
        actor: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        sequence = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO events
               (job_id, sequence, event_type, from_state, to_state, actor, detail_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id,
                sequence,
                event_type,
                from_state.value if from_state else None,
                to_state.value,
                actor,
                self._bounded_detail(detail),
                _now(),
            ),
        )

    def _transition(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        current: JobState,
        target: JobState,
        event_type: str,
        actor: str,
        detail: dict[str, Any] | None = None,
        **updates: object,
    ) -> None:
        require_transition(current, target)
        allowed_updates = {
            "failure_classification",
            "retry_metadata_json",
            "run_id",
            "worktree_ref",
            "verification_status",
            "human_review_status",
        }
        if set(updates) - allowed_updates:
            raise StateTransitionError("transition attempted unsupported job updates")
        assignments = ["state = ?", "updated_at = ?"]
        values: list[object] = [target.value, _now()]
        for column, value in updates.items():
            assignments.append(f"{column} = ?")
            values.append(value)
        values.extend((job_id, current.value))
        cursor = connection.execute(
            f"UPDATE jobs SET {', '.join(assignments)} WHERE job_id = ? AND state = ?", values
        )
        if cursor.rowcount != 1:
            raise StateTransitionError("job state changed during transition")
        self._append_event(connection, job_id, event_type, current, target, actor, detail)

    def submit(self, request: EngineeringRequest) -> SubmissionResult:
        request_json = request.canonical_json()
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT job_id, request_hash, state FROM jobs WHERE external_request_id = ?",
                (request.request_id,),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request.request_hash:
                    raise ConflictError("request identity is already bound to different content")
                connection.commit()
                return SubmissionResult(
                    existing["job_id"], False, JobState(existing["state"]), existing["request_hash"]
                )

            job_id = str(uuid4())
            connection.execute(
                """INSERT INTO jobs
                   (job_id, external_request_id, paperclip_issue_id, repository, base_sha,
                    executor, timeout_seconds, writable_paths_json, request_json, request_hash,
                    state, verification_status, human_review_status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id,
                    request.request_id,
                    request.paperclip_issue_id,
                    request.repository,
                    request.base_sha,
                    request.executor,
                    request.timeout_seconds,
                    _json(request.writable_paths),
                    request_json,
                    request.request_hash,
                    JobState.PENDING_APPROVAL.value,
                    "not_started",
                    "not_started",
                    now,
                    now,
                ),
            )
            self._append_event(
                connection,
                job_id,
                "submitted",
                None,
                JobState.PENDING_APPROVAL,
                "remote-submitter",
                {"request_hash": request.request_hash},
            )
            connection.commit()
            return SubmissionResult(job_id, True, JobState.PENDING_APPROVAL, request.request_hash)

    def approve(
        self,
        job_id: str,
        request_hash: str,
        approved_by: str,
        policy: RepositoryPolicy,
    ) -> None:
        """Trusted local owner operation; intentionally not exposed by any network interface."""
        self._validate_actor(approved_by, "approved_by")
        if not isinstance(request_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", request_hash):
            raise ApprovalError("approval request hash is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFoundError("job does not exist")
            if job["request_hash"] != request_hash:
                raise ApprovalError("approval does not match the exact request hash")
            request = validate_request(json.loads(job["request_json"]), policy.repositories)
            policy.authorize_request_scope(request.writable_paths)
            binding = policy.binding(request.repository)
            state = JobState(job["state"])
            existing = connection.execute(
                "SELECT * FROM approvals WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ApprovalError("job has a conflicting approval")
                if (
                    state == JobState.APPROVED
                    and existing["repository_identity"] == binding.repository_identity
                    and existing["effective_policy_hash"] == binding.effective_policy_hash
                ):
                    connection.commit()
                    return
                raise ApprovalError("approval exists but its repository policy no longer matches")
            if state != JobState.PENDING_APPROVAL:
                raise ApprovalError("job is not awaiting approval")
            connection.execute(
                """INSERT INTO approvals
                   (job_id, request_id, request_hash, paperclip_issue_id, repository, base_sha,
                    executor, writable_paths_json, timeout_seconds, repository_path,
                    repository_identity, effective_policy_hash, history_policy, history_branch,
                    approved_by, approved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id,
                    job["external_request_id"],
                    request_hash,
                    job["paperclip_issue_id"],
                    job["repository"],
                    job["base_sha"],
                    job["executor"],
                    job["writable_paths_json"],
                    job["timeout_seconds"],
                    binding.repository_path,
                    binding.repository_identity,
                    binding.effective_policy_hash,
                    binding.history_policy,
                    binding.history_branch,
                    approved_by,
                    _now(),
                ),
            )
            self._transition(
                connection,
                job_id,
                state,
                JobState.APPROVED,
                "owner_approved",
                approved_by,
                {"request_hash": request_hash},
            )
            connection.commit()

    @staticmethod
    def _request_from_json(request_json: str) -> EngineeringRequest:
        raw = json.loads(request_json)
        return EngineeringRequest(
            version=raw["version"],
            request_id=raw["request_id"],
            paperclip_issue_id=raw["paperclip_issue_id"],
            repository=raw["repository"],
            base_sha=raw["base_sha"],
            task=raw["task"],
            writable_paths=tuple(raw["writable_paths"]),
            executor=raw["executor"],
            timeout_seconds=raw["timeout_seconds"],
        )

    @staticmethod
    def _approval_matches(job: sqlite3.Row, approval: sqlite3.Row | None) -> bool:
        if approval is None:
            return False
        pairs = (
            ("external_request_id", "request_id"),
            ("request_hash", "request_hash"),
            ("paperclip_issue_id", "paperclip_issue_id"),
            ("repository", "repository"),
            ("base_sha", "base_sha"),
            ("executor", "executor"),
            ("writable_paths_json", "writable_paths_json"),
            ("timeout_seconds", "timeout_seconds"),
        )
        return all(job[job_key] == approval[approval_key] for job_key, approval_key in pairs)

    def claim(
        self,
        job_id: str,
        claimant: str,
        policy: RepositoryPolicy,
        history_verifier: HistoryVerifier,
    ) -> ExecutionClaim:
        self._validate_actor(claimant, "claimant")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFoundError("job does not exist")
            state = JobState(job["state"])
            if state != JobState.APPROVED:
                raise ClaimError(f"job in state {state.value} cannot be claimed")
            approval = connection.execute(
                "SELECT * FROM approvals WHERE job_id = ?", (job_id,)
            ).fetchone()
            if not self._approval_matches(job, approval):
                raise ApprovalError("approval binding is absent or no longer matches the job")
            request = validate_request(json.loads(job["request_json"]), policy.repositories)
            if request.request_hash != job["request_hash"]:
                raise ApprovalError("stored request content no longer matches its approved hash")
            policy.authorize_request_scope(request.writable_paths)
            binding = policy.binding(request.repository)
            if (
                approval["repository_path"] != binding.repository_path
                or approval["repository_identity"] != binding.repository_identity
                or approval["effective_policy_hash"] != binding.effective_policy_hash
                or approval["history_policy"] != binding.history_policy
                or approval["history_branch"] != binding.history_branch
            ):
                raise ApprovalError("repository mapping or effective execution policy changed")
            if not callable(history_verifier) or not history_verifier(
                binding.repository_path,
                request.base_sha,
                binding.history_policy,
                binding.history_branch,
            ):
                raise ApprovalError("base commit is not in the authorized committed history")
            attempt_id = str(uuid4())
            try:
                connection.execute(
                    """INSERT INTO attempts
                       (attempt_id, job_id, claimant, attempt_phase, claimed_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        attempt_id,
                        job_id,
                        claimant,
                        AttemptPhase.LAUNCH_NOT_ATTEMPTED.value,
                        _now(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ClaimError("job already has an active execution attempt") from exc
            self._transition(
                connection,
                job_id,
                state,
                JobState.DISPATCHING,
                "execution_claimed",
                claimant,
                {"attempt_id": attempt_id},
            )
            connection.commit()
            return ExecutionClaim(
                job_id, attempt_id, claimant, request, binding.repository_path
            )

    @staticmethod
    def _validate_outcome_references(outcome: ExecutionOutcome) -> None:
        if outcome.run_id is not None:
            status_plan(outcome.run_id)  # Reuse the fixed run-identity validation.
        if outcome.worktree_ref is not None and not _REFERENCE.fullmatch(outcome.worktree_ref):
            raise ValidationError("worktree reference is invalid")
        if outcome.status == ProviderStatus.COMPLETE:
            if not isinstance(outcome.candidate_evidence_id, str) or not _EVIDENCE_ID.fullmatch(
                outcome.candidate_evidence_id
            ):
                raise ValidationError("completed outcome requires a candidate evidence identity")
        elif outcome.candidate_evidence_id is not None:
            raise ValidationError("only completed outcomes may bind candidate evidence")
        if outcome.retry is not None:
            raise ValidationError("retry metadata is not present in the qualified harness contract")
        if outcome.retry_after_at is not None:
            if outcome.status != ProviderStatus.USAGE_LIMIT or not isinstance(outcome.retry_after_at, str):
                raise ValidationError("retry timing is only valid for usage-limit evidence")
            try:
                datetime.fromisoformat(outcome.retry_after_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValidationError("retry timing is not a validated timestamp") from exc

    def record_launch_intent(
        self,
        job_id: str,
        attempt_id: str,
        worktree_ref: str,
        run_id: str | None = None,
        output_dir: str | None = None,
        dispatch_session: str | None = None,
        actor: str = "executor-adapter",
    ) -> LaunchIntent:
        """Persist the one launch intent. A stale intent must be reconciled, never relaunched."""
        self._validate_actor(actor, "actor")
        if not _REFERENCE.fullmatch(worktree_ref):
            raise ValidationError("worktree reference is invalid")
        if run_id is not None:
            status_plan(run_id)
        if (run_id is None) != (output_dir is None) or (run_id is None) != (dispatch_session is None):
            raise ValidationError("output identity and dispatch session must be supplied together")
        if output_dir is not None and not _REFERENCE.fullmatch(output_dir):
            raise ValidationError("output directory reference is invalid")
        if dispatch_session is not None and not re.fullmatch(r"[0-9a-f]{64}", dispatch_session):
            raise ValidationError("dispatch session is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            attempt = connection.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND job_id = ?",
                (attempt_id, job_id),
            ).fetchone()
            if not job or not attempt:
                raise ClaimError("execution attempt does not exist")
            if JobState(job["state"]) != JobState.DISPATCHING:
                raise StateTransitionError("job is not eligible to begin a launch")
            phase = AttemptPhase(attempt["attempt_phase"])
            if phase != AttemptPhase.LAUNCH_NOT_ATTEMPTED:
                raise ClaimError("attempt already has a durable launch intent")
            intent_id = str(uuid4())
            connection.execute(
                """UPDATE attempts SET launch_intent_id = ?, worktree_ref = ?, run_id = ?,
                   launch_session_sha256 = ?, attempt_phase = ?
                   WHERE attempt_id = ? AND attempt_phase = ?""",
                (
                    intent_id,
                    worktree_ref,
                    run_id,
                    hashlib.sha256(dispatch_session.encode()).hexdigest()
                    if dispatch_session is not None
                    else None,
                    AttemptPhase.LAUNCH_IN_PROGRESS.value,
                    attempt_id,
                    AttemptPhase.LAUNCH_NOT_ATTEMPTED.value,
                ),
            )
            self._append_event(
                connection,
                job_id,
                "launch_intent_recorded",
                JobState.DISPATCHING,
                JobState.DISPATCHING,
                actor,
                {"attempt_id": attempt_id, "intent_id": intent_id},
            )
            connection.commit()
            return LaunchIntent(
                job_id, attempt_id, intent_id, worktree_ref,
                run_id, output_dir, dispatch_session,
            )

    def authorize_launch(self, intent: LaunchIntent, dispatch_session: str) -> None:
        """Consume one registry-backed authorization immediately before invocation."""
        if not isinstance(intent, LaunchIntent) or intent.dispatch_session != dispatch_session:
            raise ClaimError("launch intent is not authorized by this dispatcher session")
        if not re.fullmatch(r"[0-9a-f]{64}", dispatch_session):
            raise ClaimError("dispatcher session is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                "SELECT state FROM jobs WHERE job_id = ?", (intent.job_id,)
            ).fetchone()
            attempt = connection.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND job_id = ?",
                (intent.attempt_id, intent.job_id),
            ).fetchone()
            expected_session = hashlib.sha256(dispatch_session.encode()).hexdigest()
            if (
                not job
                or not attempt
                or JobState(job["state"]) != JobState.DISPATCHING
                or attempt["launch_intent_id"] != intent.intent_id
                or attempt["attempt_phase"] != AttemptPhase.LAUNCH_IN_PROGRESS.value
                or attempt["worktree_ref"] != intent.worktree_ref
                or attempt["run_id"] != intent.run_id
                or attempt["launch_session_sha256"] != expected_session
                or attempt["launch_authorized_at"] is not None
            ):
                raise ClaimError("launch intent is stale, replayed, or does not match the registry")
            connection.execute(
                "UPDATE attempts SET launch_authorized_at = ? WHERE attempt_id = ?",
                (_now(), intent.attempt_id),
            )
            connection.commit()

    @staticmethod
    def _outcome_document(outcome: ExecutionOutcome) -> dict[str, object]:
        retry = None
        if outcome.retry is not None:
            retry = {
                "retryable": outcome.retry.retryable,
                "retry_after_seconds": outcome.retry.retry_after_seconds,
                "reason": outcome.retry.reason.value if outcome.retry.reason else None,
            }
        return {
            "status": outcome.status.value,
            "run_id": outcome.run_id,
            "worktree_ref": outcome.worktree_ref,
            "retry": retry,
            "candidate_evidence_id": outcome.candidate_evidence_id,
            "retry_after_at": outcome.retry_after_at,
        }

    def record_outcome(
        self, job_id: str, attempt_id: str, outcome: ExecutionOutcome, actor: str = "executor-adapter"
    ) -> JobState:
        self._validate_actor(actor, "actor")
        self._validate_outcome_references(outcome)
        translated = translate_provider_status(outcome.status)
        retry_dict = None
        if outcome.retry is not None:
            retry_dict = {
                "retryable": outcome.retry.retryable,
                "retry_after_seconds": outcome.retry.retry_after_seconds,
                "reason": outcome.retry.reason.value if outcome.retry.reason else None,
            }
        elif outcome.status == ProviderStatus.USAGE_LIMIT:
            retry_dict = {
                "retryable": False,
                "retry_after_seconds": None,
                "reason": "provider_usage_limit",
                "retry_after_at": outcome.retry_after_at,
            }
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFoundError("job does not exist")
            attempt = connection.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND job_id = ?",
                (attempt_id, job_id),
            ).fetchone()
            if not attempt:
                raise ClaimError("execution attempt is missing")
            attempt_phase = AttemptPhase(attempt["attempt_phase"])
            if outcome.status in {
                ProviderStatus.RUNNING,
                ProviderStatus.COMPLETE,
                ProviderStatus.USAGE_LIMIT,
                ProviderStatus.TIMEOUT,
                ProviderStatus.INTERRUPTED,
                ProviderStatus.AMBIGUOUS_LAUNCH,
            } and attempt_phase == AttemptPhase.LAUNCH_NOT_ATTEMPTED:
                raise ClaimError("execution observation has no durable launch intent")
            if (
                attempt_phase != AttemptPhase.LAUNCH_NOT_ATTEMPTED
                and outcome.status != ProviderStatus.AMBIGUOUS_LAUNCH
                and (outcome.run_id is None or outcome.worktree_ref is None)
            ):
                raise ValidationError(
                    "post-launch outcome must bind validated run and worktree evidence"
                )
            outcome_json = _json(self._outcome_document(outcome))
            if attempt["finished_at"] is not None:
                if attempt["terminal_outcome_json"] == outcome_json:
                    connection.commit()
                    return JobState(job["state"])
                raise ConflictError("terminal observation conflicts with recorded terminal evidence")
            if attempt["run_id"] is not None and outcome.run_id not in {None, attempt["run_id"]}:
                raise ConflictError("run identity substitution is forbidden within an attempt")
            if (
                attempt["worktree_ref"] is not None
                and outcome.worktree_ref not in {None, attempt["worktree_ref"]}
            ):
                raise ConflictError("prepared worktree substitution is forbidden within an attempt")
            current = JobState(job["state"])
            if current not in {
                JobState.DISPATCHING,
                JobState.RUNNING,
                JobState.RECONCILIATION_REQUIRED,
            }:
                raise StateTransitionError("job cannot accept an executor outcome in its current state")
            target = translated.state
            if target == current:
                if (
                    outcome.status == ProviderStatus.RUNNING
                    and attempt["run_id"] == outcome.run_id
                    and attempt["worktree_ref"] == outcome.worktree_ref
                ) or (
                    outcome.status == ProviderStatus.AMBIGUOUS_LAUNCH
                    and AttemptPhase(attempt["attempt_phase"]) == AttemptPhase.UNKNOWN_AMBIGUOUS
                ):
                    connection.commit()
                    return current
                raise ConflictError("same-state observation conflicts with existing attempt evidence")
            terminal = target in {JobState.AWAITING_VERIFICATION, JobState.BLOCKED}
            finished_at = _now() if terminal else None
            if (
                outcome.status == ProviderStatus.FAILED
                and attempt_phase == AttemptPhase.LAUNCH_NOT_ATTEMPTED
            ):
                phase = AttemptPhase.LAUNCH_NOT_ATTEMPTED
            elif target == JobState.RUNNING:
                phase = AttemptPhase.KNOWN_ACTIVE_RUN
            elif target == JobState.RECONCILIATION_REQUIRED:
                phase = AttemptPhase.UNKNOWN_AMBIGUOUS
            else:
                phase = AttemptPhase.CONFIRMED_TERMINAL_RUN
            connection.execute(
                """UPDATE attempts SET provider_status = ?, run_id = COALESCE(?, run_id),
                   worktree_ref = COALESCE(?, worktree_ref), attempt_phase = ?,
                   candidate_evidence_id = COALESCE(?, candidate_evidence_id),
                   terminal_outcome_json = ?, finished_at = ?
                   WHERE attempt_id = ?""",
                (
                    outcome.status.value,
                    outcome.run_id,
                    outcome.worktree_ref,
                    phase.value,
                    outcome.candidate_evidence_id,
                    outcome_json if terminal else None,
                    finished_at,
                    attempt_id,
                ),
            )
            self._transition(
                connection,
                job_id,
                current,
                target,
                "executor_status",
                actor,
                {"attempt_id": attempt_id, "provider_status": outcome.status.value},
                failure_classification=(
                    translated.failure_classification.value
                    if translated.failure_classification is not None
                    else None
                ),
                retry_metadata_json=_json(retry_dict) if retry_dict is not None else None,
                run_id=outcome.run_id or job["run_id"],
                worktree_ref=outcome.worktree_ref or job["worktree_ref"],
                verification_status=translated.verification_status,
            )
            connection.commit()
            return target

    def reconcile_outcome(
        self,
        job_id: str,
        attempt_id: str,
        evidence: ExecutionOutcome,
        actor: str = "reconciler",
    ) -> JobState:
        """Resolve only an ambiguous attempt using validated run/worktree status evidence."""
        if evidence.status == ProviderStatus.AMBIGUOUS_LAUNCH:
            raise ValidationError("reconciliation evidence must establish a known state")
        if evidence.run_id is None or evidence.worktree_ref is None:
            raise ValidationError("reconciliation evidence must bind run and worktree identities")
        with self._connect() as connection:
            job = connection.execute("SELECT state FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            attempt = connection.execute(
                "SELECT attempt_phase FROM attempts WHERE attempt_id = ? AND job_id = ?",
                (attempt_id, job_id),
            ).fetchone()
        if not job or not attempt:
            raise NotFoundError("job or attempt does not exist")
        if (
            JobState(job["state"]) != JobState.RECONCILIATION_REQUIRED
            or AttemptPhase(attempt["attempt_phase"]) != AttemptPhase.UNKNOWN_AMBIGUOUS
        ):
            raise StateTransitionError("attempt is not awaiting reconciliation")
        return self.record_outcome(job_id, attempt_id, evidence, actor)

    def record_verification(
        self, job_id: str, evidence: VerificationEvidence, verifier: str
    ) -> JobState:
        self._validate_actor(verifier, "verifier")
        if (
            not isinstance(evidence, VerificationEvidence)
            or type(evidence.passed) is not bool
            or not _EVIDENCE_ID.fullmatch(evidence.candidate_evidence_id)
            or not _EVIDENCE_ID.fullmatch(evidence.artifact_manifest_sha256)
        ):
            raise ValidationError("verification evidence is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFoundError("job does not exist")
            current = JobState(job["state"])
            if current != JobState.AWAITING_VERIFICATION:
                raise StateTransitionError("job is not awaiting verification")
            attempt = connection.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND job_id = ?",
                (evidence.attempt_id, job_id),
            ).fetchone()
            if (
                not attempt
                or attempt["provider_status"] != ProviderStatus.COMPLETE.value
                or attempt["candidate_evidence_id"] != evidence.candidate_evidence_id
                or attempt["attempt_phase"] != AttemptPhase.CONFIRMED_TERMINAL_RUN.value
            ):
                raise ValidationError("verification is not bound to the completed candidate attempt")
            connection.execute(
                """INSERT INTO verifications
                   (job_id, attempt_id, candidate_evidence_id, artifact_manifest_sha256,
                    passed, verifier, verified_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id,
                    evidence.attempt_id,
                    evidence.candidate_evidence_id,
                    evidence.artifact_manifest_sha256,
                    int(evidence.passed),
                    verifier,
                    _now(),
                ),
            )
            target = JobState.IN_REVIEW if evidence.passed else JobState.BLOCKED
            self._transition(
                connection,
                job_id,
                current,
                target,
                "verification_completed",
                verifier,
                {
                    "passed": evidence.passed,
                    "attempt_id": evidence.attempt_id,
                    "candidate_evidence_id": evidence.candidate_evidence_id,
                    "artifact_manifest_sha256": evidence.artifact_manifest_sha256,
                },
                verification_status="passed" if evidence.passed else "failed",
                human_review_status="pending" if evidence.passed else "not_started",
                failure_classification=(
                    None if evidence.passed else FailureClassification.VERIFICATION_FAILED.value
                ),
            )
            connection.commit()
            return target

    def record_human_review(self, job_id: str, accepted: bool, reviewer: str) -> None:
        self._validate_actor(reviewer, "reviewer")
        if type(accepted) is not bool:
            raise ValidationError("accepted must be a boolean")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT state FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFoundError("job does not exist")
            if JobState(job["state"]) != JobState.IN_REVIEW:
                raise StateTransitionError("job is not in human review")
            existing = connection.execute(
                "SELECT accepted FROM human_reviews WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing:
                if bool(existing["accepted"]) == accepted:
                    connection.commit()
                    return
                raise ConflictError("conflicting human review requires an explicit supersession design")
            connection.execute(
                """INSERT INTO human_reviews (job_id, accepted, reviewer, reviewed_at)
                   VALUES (?, ?, ?, ?)""",
                (job_id, int(accepted), reviewer, _now()),
            )
            connection.execute(
                "UPDATE jobs SET human_review_status = ?, updated_at = ? WHERE job_id = ?",
                ("accepted" if accepted else "rejected", _now(), job_id),
            )
            self._append_event(
                connection,
                job_id,
                "human_review_recorded",
                JobState.IN_REVIEW,
                JobState.IN_REVIEW,
                reviewer,
                {"accepted": accepted},
            )
            connection.commit()

    def cancel(self, job_id: str, actor: str) -> JobState:
        self._validate_actor(actor, "actor")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not job:
                raise NotFoundError("job does not exist")
            current = JobState(job["state"])
            if current in {JobState.PENDING_APPROVAL, JobState.APPROVED}:
                target = JobState.CANCELLED
                failure = FailureClassification.CANCELLED_BEFORE_START.value
            elif current == JobState.DISPATCHING:
                attempt = connection.execute(
                    "SELECT attempt_phase FROM attempts WHERE job_id = ? AND finished_at IS NULL",
                    (job_id,),
                ).fetchone()
                if attempt and AttemptPhase(attempt["attempt_phase"]) == AttemptPhase.LAUNCH_NOT_ATTEMPTED:
                    target = JobState.CANCELLED
                    failure = FailureClassification.CANCELLED_BEFORE_START.value
                    connection.execute(
                        "UPDATE attempts SET finished_at = ? WHERE job_id = ? AND finished_at IS NULL",
                        (_now(), job_id),
                    )
                else:
                    target = JobState.RECONCILIATION_REQUIRED
                    failure = FailureClassification.CANCELLATION_TERMINATION_UNVERIFIED.value
            elif current == JobState.RUNNING:
                target = JobState.RECONCILIATION_REQUIRED
                failure = FailureClassification.CANCELLATION_TERMINATION_UNVERIFIED.value
            else:
                raise StateTransitionError("job cannot be cancelled in its current state")
            self._transition(
                connection,
                job_id,
                current,
                target,
                "cancellation_requested",
                actor,
                {"execution_started": current in {JobState.DISPATCHING, JobState.RUNNING}},
                failure_classification=failure,
            )
            connection.commit()
            return target

    def get_report(self, job_id: str) -> JobReport:
        with self._connect() as connection:
            job = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not job:
            raise NotFoundError("job does not exist")
        retry = json.loads(job["retry_metadata_json"]) if job["retry_metadata_json"] else None
        return JobReport(
            job_id=job["job_id"],
            paperclip_issue_id=job["paperclip_issue_id"],
            request_hash=job["request_hash"],
            executor=job["executor"],
            repository=job["repository"],
            base_sha=job["base_sha"],
            execution_state=job["state"],
            failure_classification=job["failure_classification"],
            retry_metadata=retry,
            run_id=job["run_id"],
            worktree_ref=job["worktree_ref"],
            verification_status=job["verification_status"],
            human_review_status=job["human_review_status"],
        )

    def list_events(self, job_id: str, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValidationError("event limit must be from 1 to 100")
        with self._connect() as connection:
            exists = connection.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not exists:
                raise NotFoundError("job does not exist")
            rows = connection.execute(
                """SELECT sequence, event_type, from_state, to_state, actor, detail_json, created_at
                   FROM events WHERE job_id = ? ORDER BY sequence LIMIT ?""",
                (job_id, limit),
            ).fetchall()
        return [
            {
                "sequence": row["sequence"],
                "event_type": row["event_type"],
                "from_state": row["from_state"],
                "to_state": row["to_state"],
                "actor": row["actor"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
