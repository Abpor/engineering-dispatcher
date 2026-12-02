# Engineering Dispatcher architecture

ENG.2A.2 keeps submission, trusted owner approval, execution, independent
verification, human acceptance, and later Git promotion as different operations.
It is a broker, not a general-purpose workflow scheduler.

The package is split by responsibility:

- `schema.py` validates the exact versioned request and computes its SHA-256.
- `policy.py` maps a logical repository to a server-owned path and fingerprints
  the resolved repository identity and effective execution policy.
- `registry.py` durably stores requests, approval snapshots, attempts, launch
  intent, verification evidence, review, and append-only events.
- `planning.py` constructs fixed argument arrays for the installed harness.
- `codex_build.py` is the disabled-by-default adapter. It takes trusted local
  configuration and an injectable command runner.
- `orchestration.py` connects explicit local submit/approve/claim/execute calls;
  it is not a listener or unattended scheduler.
- `artifacts.py` collects only fixed, bounded local artifact names.
- `state.py`, `executor.py`, and `results.py` define typed outcomes and bounded
  result/audit projections.

The intended trust flow remains:

```text
Paperclip request (untrusted)
  -> narrow submission/query interface
  -> SQLite broker and separate trusted owner approval
  -> locally enabled Codex Build adapter
  -> untrusted generated artifacts
  -> independent verification -> human review -> separate Git promotion
```

No remote owner-approval interface is implemented. Clients select a logical
repository, never a filesystem path, executable, environment, provider, or flag.
Approval records the resolved repository path/identity, effective policy hash,
committed-history policy, exact request hash, base SHA, executor, writable scope,
and timeout. Claim revalidates the complete stored request against current policy
and calls a trusted history verifier. The committed-history policy is: the SHA
must be a commit reachable from the configured source branch in the permitted
repository. Mapping or policy drift invalidates the approval.

SQLite is the coordination boundary. `BEGIN IMMEDIATE`, unique request identity,
one active attempt, immutable event triggers, exclusive run reservation, and a
session-bound one-shot launch gate prevent duplicate submission or silent
relaunch. Attempt phases distinguish
not-attempted, launch-in-progress, known active, confirmed terminal, and unknown.

The eventual owner workflow stays simple:

1. Submit a coding prompt from Paperclip.
2. Approve the exact request through a trusted owner operation.
3. Execute using Codex Build.
4. Return independently verified results.
5. Accept or request revisions; promotion remains separate.

## Security boundary and current status

`--allow` mirrors harness validation and limits requested write scope, but it is
not a complete sandbox. A Git worktree also provides organization, not OS
containment. Effective UID, filesystem permissions, namespaces, egress, process
execution, executable ownership, and credential isolation require live
qualification before enablement.

Current tests use temporary directories, injected command results, and disposable
local Git repositories. They demonstrate broker logic and adapter validation only.
They do not qualify
the installed harness, a live provider, sandbox strength, SSH/IPC, Paperclip,
verified termination, or Git promotion.
