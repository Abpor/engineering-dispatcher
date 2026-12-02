# Engineering Dispatcher

**Approval-bound execution infrastructure for AI coding agents.**

Engineering Dispatcher provides a deterministic coordination layer
between AI orchestration systems and trusted engineering executors.

It separates task submission, authorization, execution, evidence
collection, independent verification and human review, so that
requesting work does not automatically confer permission to execute
or promote it.

Developed as part of the nCrypt engineering ecosystem.

## Project status

**Experimental — attended local execution qualified.**

The core implementation has passed 63 independent unit tests,
historical executor compatibility testing, and an attended live
coding qualification with six independently passing acceptance tests.

Remote submission, unattended execution and production-grade
isolation remain outside the currently qualified release.

## Why Engineering Dispatcher?

AI orchestration systems are increasingly capable of identifying,
planning and delegating engineering work. However, directly granting
an orchestrator unrestricted access to development infrastructure
creates unnecessary operational and security risks.

Engineering Dispatcher introduces an explicit authorization and
execution lifecycle between these systems.

Its objectives are:

- Keep execution authority separate from task submission.
- Bind approval to an exact request and repository policy.
- Prevent duplicate or ambiguous execution.
- Preserve durable execution evidence.
- Separate implementation completion from independent verification.
- Keep Git promotion under explicit human control.
- Avoid unnecessary model inference for deterministic coordination.

## Architecture

```mermaid
flowchart TD
    O[Orchestration system] -. Planned integration .-> S[Task submission]
    S --> V[Request validation]
    V --> R[(SQLite job registry)]
    H[Trusted owner] --> A[Independent approval]
    A --> R
    R --> C[Authorized execution claim]
    C --> W[Git worktree preparation]
    W --> E[Codex Build adapter]
    E --> D[Execution evidence]
    D --> T[Independent verification]
    T --> U[Human review]
    U -. Separate authorization .-> P[Git promotion]
```

The broker is not itself an LLM or coding agent. It coordinates
execution through deterministic Python code.

## Features

| Capability | Description |
|---|---|
| Request validation | Versioned request schema and bounded input |
| Repository policy | Server-owned repository mappings and writable scopes |
| Approval binding | Authorization tied to request content and policy |
| Durable registry | SQLite-backed jobs, attempts and audit events |
| Idempotency | Duplicate submission detection |
| Launch authorization | Durable one-shot execution intent |
| Git integration | Committed-history and linked-worktree validation |
| Executor adapter | Integration with an existing Codex Build harness |
| Reconciliation | Explicit handling of uncertain execution outcomes |
| Evidence collection | Bounded artifact parsing and candidate identity |
| Human oversight | Independent verification and review states |

## Design principles

### Explicit authority

Submitting a request is not equivalent to approving it.

Approvals are bound to the exact request and effective repository
policy. Execution is disabled by default and requires an explicitly
enabled, trusted local executor.

### Deterministic coordination

The broker does not require model inference for validation,
authorization, state management or evidence collection.

Model usage occurs within the configured coding executor.

### Fail closed

Uncertain execution outcomes require reconciliation rather than
blind retry or automatic provider fallback.

### Human-controlled promotion

Implementation completion is not deployment approval.
Independent verification, human acceptance and Git promotion
are distinct operations.

## Repository structure

```text
src/engineering_dispatcher/
    schema.py          Request validation and hashing
    policy.py          Repository and Git history policy
    registry.py        Durable job and approval management
    state.py           Execution lifecycle
    planning.py        Fixed execution command plans
    executor.py        Executor interfaces
    codex_build.py     Codex Build integration
    artifacts.py       Evidence collection
    orchestration.py   Local execution lifecycle
    results.py         Bounded result serialization
    errors.py          Typed domain errors

tests/                 Independent and simulated test coverage
docs/                  Architecture, protocol and qualification
```

## Development and testing

The broker uses the Python standard library and SQLite.

Python 3.11 or later is recommended. Git is required for the
repository and linked-worktree tests.

Run the test suite from the repository root:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The offline test suite does not require an AI subscription,
provider credentials or access to a production executor.

Some tests create temporary directories in their working
directory, so run them from a writable development checkout.

## Executor integration

Live execution currently targets a separately installed Codex
Build harness providing the following interfaces:

- Worktree and task preparation.
- Bounded coding execution.
- Durable run metadata.
- Read-only execution status.
- Candidate manifests, patches and evidence artifacts.

The Codex Build harness itself is not distributed in this
repository. Its installed interface and security configuration
must be independently qualified before enabling live execution.

The present release provides a Python integration interface,
not a standalone remote execution service.

## Security considerations

Engineering Dispatcher is not a complete sandbox or a substitute
for operating-system isolation.

Deployments must independently establish:

- Trusted executor and repository configuration.
- Appropriate operating-system identities and permissions.
- Credential isolation.
- Network and filesystem restrictions.
- Independent owner authorization.
- Safe handling of uncertain execution and recovery.

Do not expose the local broker interface directly to untrusted
network clients.

Automatic retries, provider fallback and Git promotion are not
part of the qualified execution workflow.

Raw execution logs, prompts, credentials, patches and operational
databases must remain outside the public repository.

See the [threat model](docs/threat-model.md) for more detail.

## Documentation

- [Architecture](docs/architecture.md)
- [Job protocol](docs/job-protocol.md)
- [State machine](docs/state-machine.md)
- [Executor adapter](docs/real-executor-adapter.md)
- [Threat model](docs/threat-model.md)
- [Qualification procedure](docs/qualification.md)

## Roadmap

- [x] Approval-bound job registry
- [x] Deterministic execution planning
- [x] Codex Build adapter
- [x] Historical executor compatibility
- [x] Attended local execution qualification
- [x] Independent coding verification
- [ ] Restricted remote submission and status retrieval
- [ ] Paperclip orchestration integration
- [ ] Remote execution boundary qualification
- [ ] Broader operational recovery qualification

## Licence

Engineering Dispatcher is released under the
[MIT Licence](LICENSE).

External executors and services remain subject to their
respective licences and terms.
