# Job protocol

## Request and scope

Version 1 contains exactly `version`, canonical `request_id` and
`paperclip_issue_id` UUIDs, logical `repository`, lowercase 40-hex `base_sha`,
UTF-8 `task`, `writable_paths`, fixed `executor: codex-build`, and integer
`timeout_seconds`. Limits are 64 KiB task, 96 KiB encoded request, 1–32 paths,
240 bytes per path, and 60–7200 seconds.

Writable paths are normalized relative POSIX strings. Absolute/empty paths,
control characters, backslashes, any `..` substring, `.git` components, and
duplicates are rejected. Sorted scope is included in canonical JSON and its
SHA-256 request hash. Effective repository policy separately approves top-level
roots. Task text is data, never authorization.

## Separate operations

Submission creates `pending_approval` and is idempotent by request UUID/hash. The
trusted local approval operation records the exact request and resolved repository
and policy binding; it is not a remote request field or RPC. Claim re-parses the
stored JSON through the current validator, rechecks the hash/scope/policy, and
requires a trusted verifier to confirm the commit is reachable from the configured
source branch in that repository.

Claim creates an attempt in `launch_not_attempted`. After preparation and
exclusive output reservation, the broker stores a unique launch intent, run ID,
dispatch-session binding, and exact worktree. A one-shot registry gate authorizes
invocation. A restart finding `launch_in_progress` reconciles status; it does not
invoke again. A new run identity cannot replace the bound run in an attempt.

Verification contains exact attempt ID, candidate evidence ID, artifact manifest
hash, decision, verifier, and timestamp. A boolean alone is not accepted. Human
review is independent and immutable in this milestone: identical replay is a
no-op and conflict is rejected. Git promotion is not implemented.

## Bounded outputs

Public job results contain only fixed job/issue/request/executor/repository/base,
state, typed failure/retry, run/worktree, verification, and review fields. Audit
events and nested detail have explicit allowlists and aggregate limits. Raw
provider errors, free-form retry reasons, task text, logs, credentials, process
environment, and arbitrary artifact data are never exported.

`diff.patch`, summaries, reports, messages, environments, and errors remain local
untrusted evidence. Safe future Paperclip fields are fixed identifiers, typed
state, counts, validated timestamps, and artifact hashes. A publisher must still
apply its own authorization and output bounds.
