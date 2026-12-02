# State machine

| Job state | Meaning | Allowed next states |
|---|---|---|
| `pending_approval` | Submitted, not authorized | `approved`, `cancelled` |
| `approved` | Exact request and effective policy approved | `dispatching`, `cancelled` |
| `dispatching` | Attempt claimed; launch may or may not have started | `running`, `awaiting_verification`, `blocked`, `reconciliation_required`, `cancelled` only when launch was not attempted |
| `running` | Matching run is known active | `awaiting_verification`, `blocked`, `reconciliation_required` |
| `awaiting_verification` | Confirmed completion; candidate not verified | `in_review`, `blocked`, `reconciliation_required` |
| `in_review` | Evidence-bound verification passed; human decision stored separately | terminal in this milestone |
| `blocked` | Typed terminal failure or failed verification | terminal pending a future owner protocol |
| `reconciliation_required` | Launch/run/termination is ambiguous | `running`, `awaiting_verification`, `blocked`, `cancelled` with validated evidence |
| `cancelled` | Never launched, or future positive reconciliation proved inactive | terminal |

Attempts independently record `launch_not_attempted`, `launch_in_progress`,
`known_active_run`, `confirmed_terminal_run`, or `unknown_ambiguous`.

An identical running observation is a no-op. An identical terminal observation is
a safe replay. A different run/worktree or conflicting terminal observation fails
closed. Ambiguous launch stays unfinished so the one-active-attempt constraint
prevents a restart from claiming or launching again. Reconciliation accepts only
typed status evidence binding both run and worktree.

Provider statuses map deterministically. `complete` requires a candidate evidence
identity and reaches verification, while usage limit, timeout, interruption, and
failure use distinct typed failure classifications. Ambiguity reaches
`reconciliation_required`. There is no generic state mutation operation.

Cancellation before launch may become `cancelled`. Once a durable launch intent
exists, cancellation only records `cancellation_termination_unverified` and
requires positive matching-run inactivity evidence; a signal, SSH disconnect, or
wrapper timeout is insufficient.

## Future resume authorization

Resume is intentionally disabled. A future protocol must be a trusted owner
operation that names the blocked/ambiguous parent attempt, exact run, reason code,
new approval/policy snapshot, and a unique child attempt. It must verify provider
support and persist the parent relationship before invocation. It may not retry
usage limits automatically, replace a run identity in place, or switch providers.
