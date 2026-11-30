# Model service operations

CLI, TUI and MCP use HTTP by default. Selection order: explicit options,
environment, main-config `model_client`, sidecar config. Use `--legacy-storage`
(or explicit `--db`) for direct legacy access. HTTP failures never trigger
fallback. Default URL: `http://localhost:9091/`.

## Task editing

### Backlog and ready-to-start work

`idea` means backlog/uncommitted work; `todo` means ready to start. Native
model schema v2 preserves both states. CLI/MCP creation with an idea state
creates it atomically rather than converting it to todo. JSON `create_task`
can include `initial_status: "idea"` or `"todo"`; omitting it retains the
existing todo default. The CLI's existing creation default remains idea.

Promote or return unstarted work explicitly:

```sh
frog task status TASK_ID --workflow-status todo
frog task status TASK_ID --workflow-status idea
```

These operations use the current revision and require unassigned work or its
current owner. Ideas cannot be claimed directly. Promotion preserves unmet
dependencies, so todo can still appear blocked and cannot be claimed until
its prerequisites are done. Active work cannot be demoted directly to idea.
Preassigned todo work can be claimed by its existing owner, not a competitor.
Ideas may be cancelled under the same owner-or-unassigned rule. Legacy git
status/notes are not silently accepted by the model status endpoint.

Fresh migration checkpoints use model schema v2. Existing native model stores
require the explicit `sqlite::upgrade_idea_schema` upgrade, or opt-in native
server startup with `FROG_MODEL_UPGRADE_IDEA=1` after taking a backup. The
upgrade is transactional and checks foreign keys; customized task/schema
objects require a separate adapter. Legacy mode is never upgraded by this flag.

`frog task edit ID --title TEXT --priority p1 --why TEXT --what TEXT --roi-note TEXT`
and `--repo MODEL_REPOSITORY_ID` use revision-checked atomic edits. Omitted fields
are preserved; an empty metadata string clears the note. Workflow, assignee and
status-observation time are unchanged. Receipts/events are replay-safe. The token
currently authenticates as `local-client`; other actor overrides are refused.

## Task lifecycle and recovery

`frog task claim ID --agent local-client` creates an exclusive repository lease
and returns its exact `lease_id`; keep it for finish or takeover. Workflow may
then advance with `frog task status ID --workflow-status published`.
`frog task finish ID --agent local-client --lease-id LEASE_ID` requires the
authenticated assignee, `published` status, the matching active lease, and a
current successful server-side verification receipt for the revision being
finished. It refuses `--no-verify`; failed verification leaves the task and
lease unchanged. `task status --workflow-status done` is refused. Verification
is still a build gate, not source-commit attestation.

`frog task takeover ID --lease-id LEASE_ID --reason TEXT [--agent local-client]`
is deliberate recovery of an inactive assignment, not implicit claiming. The
server must be started with `FROG_MODEL_ALLOW_TAKEOVER=1`. The caller supplies a
host-created active lease owned by `local-client` with no competing lease; the
model checks the observed assignee and revision, refuses terminal tasks and
unsatisfied dependencies, records the change in `frog_model_task_takeovers`, and
never invents review, publication or status-observation time.
`frog task takeovers ID` reads that audit trail. `frog task history ID` reads the task's
history imported from legacy Frog (`frog_model_task_history`, `GET …/task-history?task=ID`,
paged by `position`). Check for active work before
using takeover: the model enforces coordination, not human inactivity.

## Conflicts

`frog task conflict ID OTHER [--reason …] [--remove]` records that two tasks must not be in
progress at the same time (symmetric, stored once). While one is `in_progress` the other
cannot be claimed and shows `blocked` on the board, with `conflicts` and
`conflicts_in_progress` lists. Adding an existing pair, or removing a missing one, is
idempotent; both endpoints must exist.

## Providers

`frog provider pull --source jira --file normalized.json`, `outbox`, and configured
Asana/Linear/Jira `sync` use the API. Adapter configs need `repo_ref` naming a model
repository for new tasks. Original external IDs and why/what notes are retained.
Pulls update source-owned, unassigned tasks with revision checks; locally assigned
tasks conflict. Each item is a transaction, not an atomic batch. Outboxes paginate.
`idea` stays `idea`; `open` maps to `todo`. Manually `blocked` items are refused because blocking
must be represented by dependencies. Explicit adapter status maps can resolve this.

## Build verification

`frog task verify ID --target verify` runs targets configured on the server with
`FROG_MODEL_BUILD_CONFIG=/private/path/build-targets.json`:

```json
{"local":{"MODEL_REPOSITORY_ID":{"verify":{
  "argv":["/absolute/path/to/cargo","test","--features","sqlite,http"],
  "cwd":"/absolute/server/repository/rust/frog-model",
  "timeout_seconds":120
}}}}
```

Clients submit only task, target and operation ID, never commands or paths.
The runner removes the bearer token from child environment, suppresses output,
and records pass/fail against the revision read before execution. An edit during
the build causes receipt publication to conflict. Clients cannot forge receipts.
Durable reservations prevent concurrent/interrupted runs from being repeated;
completed results replay. Targets must be trusted bounded foreground commands:
timeout stops the direct child, not detached descendants. Set the client timeout
above the target timeout. Verification is a finish gate but is not source-commit
attestation.

## Exclusive leases

```sh
frog lock acquire --scope-key repo:build --lock-kind exclusive \
  --agent local-client --lease-seconds 60
frog lock renew LEASE_ID --lease-seconds 60
frog lock release LEASE_ID
frog lock list
```

Leases are workspace-scoped, exclusive, server-timed (1–3600 seconds), and fenced
by lease ID. Expired scopes can be reacquired; old owners/IDs cannot release a
replacement. They are advisory scope leases, not legacy file/working-tree lock
enforcement. File/PID/shared-kind/force/reason/ETA metadata and inactive history
remain unsupported with explicit errors. All tokens currently share `local-client`;
this is not multi-principal authorization.

MCP exposes task edit/verify/claim/finish/takeover/takeover history, provider
import/outbox and lock acquire/list/renew/release through the same backend.
`frog_task_finish` carries the exact `lease_id`; `frog_task_takeover` carries the
lease and reason. Other unavailable legacy operations still fail explicitly;
this is not complete CLI/TUI/MCP parity.

## Errors

A failed request answers `{error, code, reason}`; `reason` is the model's own message.

| `code` | HTTP | Meaning | Examples |
|---|---|---|---|
| `invalid` | 400 | The request is wrong; fix it | `IDs must be 1-120 ASCII identifier characters`, `invalid title`, `limit must be 1-200` |
| `refused` | 409 | Valid, but the current state or policy forbids it (`frog_model::POLICY_REFUSALS`) | `explicit pause or handoff of current work is required` (another assigned task is neither paused nor handed off), `completion requires current runner evidence and exact live lease`, `dependency would create a cycle` |
| `unsupported-format` | 409 | A data format version the model does not support without explicit migration | `unsupported data format 20200101-1; explicit migration to 20261020-3 required` |
| `storage` | 503 | The store failed; `error` stays `storage operation failed`, `reason` adds the bounded SQLite detail | `atomic operation failed (database is locked)` |

Planner errors are recognised by re-planning the request (deterministic, no storage);
anything unrecognised is reported as `storage`. A 409 that carries `items` instead of a
`code` is an operation that did not change state (a precondition did not hold: unknown
repository or task id, stale revision, taken lease) or an operation id reused for a
different request. The Python client raises `ModelError` with code `invalid_request`,
`refused`, `unsupported_format` or `unavailable` and the reason as its message. The same
kinds are the WIT 0.3.0 `model-error` cases returned by the planner component.
