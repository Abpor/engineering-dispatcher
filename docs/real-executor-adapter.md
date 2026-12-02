# Codex Build adapter

Production execution remains disabled unless trusted local configuration sets
`CodexBuildConfig.enabled=True`. The only integrated entry point is
`LocalExecutionBroker`; it is an explicit local operation, not a service or a
scheduler. Submission does not approve, approval does not execute, and no remote
identity is given an approval or arbitrary-command operation.

## Preparation and task installation

The broker claims an independently approved registry row, revalidates repository
identity, effective policy, the configured history branch, and reachability of the
exact base SHA, then invokes:

```text
/usr/local/bin/codex-build-new --repo PATH --name SLUG --base EXACT_SHA --strict --json
```

The installed response includes `source_dirty_paths` and `next`. `next` is data
only and is never executed. `base_ref` must equal the SHA passed to `--base`; the
expected source branch comes from repository policy, and the qualified filesystem
identity is `zfs`.

The generated task file must initially be the regular, singly linked, service-owned
skeleton at the exact external task-root destination. The broker opens it without
following links, installs the exact approved UTF-8 bytes, changes it to mode 0600,
fsyncs it, and verifies byte count, SHA-256, type, owner, link count, and mode. It
then revalidates that the worktree is a clean linked worktree on the generated
branch at the approved HEAD. Partial preparation is retained for reconciliation;
the broker never deletes or blindly recreates it.

## Durable run correlation

For each claimed attempt the broker derives `broker-<attempt UUID hex>` and creates
that directory exclusively beneath the configured run root with mode 0700. A
collision fails; there is no suffixing or reuse. The registry records the run ID,
worktree, intent ID, and a hash of a process-local dispatch session before launch.
Immediately before process creation the adapter consumes that authorization through
a one-shot registry gate. A constructed `LaunchIntent` does not pass the gate,
replay fails, and a restart loses the process-local session, so stale intent
requires reconciliation instead of relaunch.

The implementation argv includes the reserved destination:

```text
/usr/local/bin/codex-build --worktree DIR --task-file FILE --out RESERVED_DIR \
  [--allow RELATIVE ...] --timeout SECONDS
```

This remains collision-safe despite the harness using `mkdir -p`, because the
broker, not the harness or client, reserves the destination. The adapter confirms
the directory remains empty, service-owned, and mode 0700 before authorization.

The exact qualified environment is `HOME=/root`,
`PATH=/usr/local/bin:/usr/bin:/bin`, and `LANG=C.UTF-8`. The adapter deadline is the
approved harness timeout plus bounded finalization grace. Failure before process
creation is distinct from adapter timeout and output overflow after creation.
After nonzero exit, timeout, or overflow, one bounded read-only `status --run`
reconciliation is attempted. Killing the wrapper is never child/process-group/unit
or lock termination evidence.

## Status and artifacts

Status parsing uses `state`, permits only documented upstream fields, and binds the
run, worktree, base, branch, HEAD, task hash, writable paths, and timeout against
preparation plus `run.json`. Terminal observations require false lock/wrapper/
child/process-group/unit activity, a known inactive unit state, and no drift.
Unknown activity is ambiguous. Usage limit is blocked with no automatic retry or
fallback; a valid retry timestamp is preserved when present.

Complete evidence requires real-format `run.json`, `summary.json`, `manifest.json`,
`artifact-problems.json` (including the empty-array form), and `diff.patch`. The
manifest is a candidate-file manifest, not an artifact inventory. Missing,
truncated, inconsistent, unhealthy, or conflicting evidence prevents completion.
Descriptor-relative, nonblocking, no-follow reads reject symlinks, non-regular
files, wrong owners, hard links, oversized files, unsafe directories, and FIFOs or
devices before a blocking read.

Raw reports, summary text, patches, final messages, task content, environments,
provider errors, and logs remain local. The public projection contains only typed
state, fixed identifiers, counts, validated timestamps, and hashes. Candidate
identity binds the approved request, attempt/run identity, manifest hash, and diff
hash, so irrelevant status observations do not change it.

Local usage constructs `RepositoryPolicy`, `JobRegistry`, `GitHistoryVerifier`,
an explicitly configured `CodexBuildAdapter`, and `LocalExecutionBroker`. Call
`submit(raw)` first, then the separate trusted `approve(job_id, request_hash,
owner)` operation, and only under attended authority call
`execute_approved(job_id)`. There is no combined submit-and-run operation.
