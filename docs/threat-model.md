# Threat model

## Assets and trust

Protected assets are host filesystem integrity, authorized repository history,
approval authority, credentials, execution capacity, and accurate attempt and
review evidence. Requests, task text, executor output, patches, summaries, and
artifact JSON are untrusted. Trusted inputs are local broker configuration, the
owner approval operation, database integrity, the installed executable identity,
and the independently qualified commit-history verifier.

## Controls

- Strict request field equality, sizes, UUIDs, lowercase SHA, 60–7200 second
  timeout, and fixed executor reject request smuggling.
- Writable paths reject absolute/empty paths, every `..` substring, control
  characters, backslashes, non-normalized paths, and `.git` components. Effective
  policy restricts top-level roots. This matches pre-approval harness validation;
  it is not represented as OS isolation.
- Fixed argv, `shell=False`, a minimal explicit environment, bounded execution
  time/output, and no passthrough flags prevent command/environment injection.
- The server resolves repository identifiers. Approval binds the resolved path
  identity and effective policy hash. Execution revalidates both plus commit
  reachability in authorized history.
- Preparation output must have the installed-contract fields (including dirty-path
  and inert `next` data) and expected
  repository, commit, refs, generated slug/branch, worktree root, task root,
  filesystem, ownership, types, and clean-source flag. The skeleton is safely
  replaced with exact approved task bytes. Symlinks and path escapes fail closed.
- Exclusive run reservation and durable session-bound launch intent precede a
  one-shot registry authorization. Run/worktree bindings cannot be replaced.
  Identical observations replay safely; conflicts fail closed.
- Wrapper timeout/disconnect/nonzero after invocation is ambiguous, never proof
  of underlying termination. Stale dispatching state is not relaunched.
- Usage limits block. There is no automatic retry, resume, provider switch, or
  free-form retry/error publication.
- Completion, evidence-bound independent verification, human review, and Git
  promotion are separate. Review replay is idempotent; conflicting review is
  rejected because no supersession protocol exists.
- Artifact collection uses descriptor-relative nonblocking no-follow opens,
  regular-file/owner/link checks, installed schemas, run binding, and bounds.
  FIFOs/devices are rejected before blocking; content is never executed.
- Public result/audit projections exclude task text, raw logs, environments,
  credentials, provider errors, and arbitrary files.

## Remaining threats

The installed harness may read or execute beyond intended scope if its sandbox or
effective OS identity permits it. `--allow` does not prevent reads, child process
execution, kernel attacks, symlink races elsewhere, or writes already available
to that identity. Live cancellation is not successful until status evidence says
the matching run is inactive. Database permissions, backups, crash durability,
restricted ingress/IPC, display escaping for generated text, and live sandbox
properties still require independent qualification.
