# Qualification

## ENG.2A.2C offline result

Run from the repository root:

```text
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The suite uses injected runners and disposable local Git repositories. It never
invokes the installed Codex Build executors, a provider, credentials, network,
systemd, Docker, or a production service. It covers installed preparation/status
shapes, skeleton replacement, exact SHA/branch/repository binding, historical
artifact shapes, hostile file types, stable evidence identity, exclusive output
reservation, one-shot launch authority, Git verification, timeout/overflow
ambiguity, usage limits, and the explicit local lifecycle.

This establishes implementation behavior only. It does not establish live Codex
execution, provider behavior, production isolation, independent verification,
human acceptance, or promotion authorization.

## Recommended ENG.2A.3 local qualification

This is a separately approved, attended procedure performed by an independent
operator. Use a disposable Git repository and disposable task, worktree, run, and
registry roots. Do not use the canonical checkout or production credentials.

1. Record owner, mode, version/source information, and SHA-256 for installed
   `codex-build-new` and `codex-build`. Compare preparation, `--out`, run metadata,
   status, and artifact behavior with the reviewed contracts.
2. Create a two-commit repository on configured `main`. Test the real history
   verifier with reachable, unrelated, missing, wrong-branch, non-repository, and
   symlinked inputs.
3. Configure canonical disposable roots, expected UID, `filesystem=zfs`, exact
   history branch, and qualified environment. Confirm execution is disabled.
   Submit and locally approve one harmless one-file task; record request/task hashes.
4. Enable execution only for the attended process. Stop after preparation. Verify
   source repo/branch/base, linked worktree/branch/HEAD, skeleton destination,
   installed task bytes/hash, UID, mode 0600, link count, and cleanliness. Repeat
   negative dirty-source, wrong identity, symlink/hard-link, filesystem, and
   pre-existing-destination cases.
5. Inspect `broker-<attempt>` and durable intent. Confirm mode 0700, emptiness,
   exact run identity, collision rejection, and that clients cannot select `--out`.
6. Permit one launch. Record exact argv/environment and matching fsynced `run.json`.
   With separate disposable attempts, fault before process creation, after
   authorization, at wrapper nonzero exit, adapter timeout, output overflow, and
   restart after intent. Prove ambiguous attempts reconcile and never relaunch.
7. During execution verify matching wrapper, child, process group, unit, and lock.
   At completion independently verify all inactive. Unknown activity and drift must
   fail closed. Separately induce harness timeout and sanitized usage limit; confirm
   no retry/fallback and only validated retry timing is retained.
8. Collect copied/sanitized evidence. Verify real run, summary, candidate manifest,
   empty artifact-problem array, and diff. Repeat missing/truncated/conflicting,
   symlink, hard-link, FIFO, device, owner, size, and race cases. Confirm the public
   projection contains no raw task, patch, report, final message, environment, log,
   or provider error.
9. Have an independent verifier test the exact candidate evidence ID and hashes.
   Record implementation completion, collection, independent tests, exact-candidate
   verification, and human acceptance separately. No worker self-attestation.
10. Disable execution and review sandbox/UID/mount/network/resource isolation and
    recovery. Require owner sign-off for any later production enablement. Do not
    commit, promote, deploy, expose approval remotely, enable unattended execution,
    or add automatic retry/resume/fallback in ENG.2A.3.

Remaining assumptions are installed binary identity, zfs/UID behavior, OS sandbox
and credential isolation, real process-tree/unit cleanup, provider and restart
behavior under faults, and independent operational acceptance. They are unqualified.
