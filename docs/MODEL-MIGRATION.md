# Frog model and full-fidelity data migration

## Decision and current implementation

Extend the existing `rust/frog-model` planner as the shared deterministic
domain core. Keep SQLite/D1 execution, authorization, clocks, process/network
I/O, filesystem/VFS identity and presentation in host adapters. Prioritize
full legacy data migration before migrating more UI or transport code.

Implemented foundations on this branch:

- `data_format::DataFormatVersion`: validated calendar date plus positive
  numeric revision, serialized as a string such as `20261020-3`.
  `require_current` explicitly rejects unsupported versions; chronological
  ordering alone never implies compatibility. The current constant reserves
  the first migration-manifest format; no existing database is relabelled.
- WIT now exposes all current Rust `Command` variants, including revisioned
  edits, provider import/outbox, verification and locks.
- HTTP dependencies are optional behind `http`, leaving the default planner
  suitable for core WASM; `component` builds the typed WIT interface.
- Native `frog-model-migrate inventory` produces a date-versioned inventory
  from SQLite's online backup API, with optional exclusive snapshot creation,
  exact snapshot SHA-256 and typed logical-content fingerprints.
- `frog-model-migrate dry-run` assesses per-field coverage, model-valid core
  candidates, repository/provider identities, dependencies and timestamps from
  the same immutable snapshot. Mapping rules live in portable `import_rules.rs`.
- `frog-model-migrate simulate` imports a typed preservation envelope into a
  disposable SQLite destination and verifies every row/column/schema record
  and the exact snapshot against the source inventory. Its codec is portable.
- `frog-model-migrate project` imports supported repository/task/provider/edge
  data into operational model tables on a disposable destination, using pure
  Rust seed plans and field-by-field source reconciliation.
- `frog-model-migrate stage` saves that verified projection as a new durable
  staging checkpoint; `resume` verifies it against an explicit source snapshot
  without replaying writes or activating it as a workspace.
- Native model schema v2 preserves `idea` as backlog/uncommitted work, distinct
  from `todo` (ready to start). Claims accept only `todo`. Revision-checked
  promotion/demotion between `idea` and `todo` is explicit and owner-or-unassigned;
  promotion does not bypass dependency checks. A preassigned todo may be claimed
  by its existing owner, never by a competitor. Create requests can set
  `initial_status` to `idea` or `todo`; omission retains the existing `todo`
  JSON behavior. CLI/MCP `--workflow-status idea` and provider ideas stay ideas.

### Model-first coordination commands

The CLI and MCP adapters expose the coordination domain through the model
contract without opening a legacy database:

- `lock list|acquire|release|renew` operates on exact, time-bounded repository
  leases. Model leases are exclusive; file, PID, force, reason and ETA metadata
  are refused rather than silently discarded. Release and renewal name the
  exact live fencing id.
- `task claim` atomically acquires the repository lease and moves a `todo` task
  to `in_progress` for the authenticated `local-client` actor. Direct
  `--workflow-status in_progress` is refused: claim is the only start path.
- `task status` accepts revision-checked `idea`, `todo`, `review`, `published`
  and `cancelled` changes. Direct `done` is refused; `task finish` consumes a
  fresh fenced verification result and the exact lease in one server write.
  See [fenced-native-completion.md](fenced-native-completion.md).
- `task pause|resume|handoff|takeover` park, resume and transfer work with
  explicit reasons, observed revisions and exact leases. See
  [native-work-handoff.md](native-work-handoff.md).
- Top-level `frog status` reports workspace or repository task counts and
  active leases from model reads. The model has no filesystem file registry,
  so the JSON result names `files` in `unrepresented` instead of rendering an
  observed zero.
- `frog agent whoami` reports the model-authenticated actor (`local-client`)
  and a stable session, with `registered: false` because the model has no
  mutable agent registry.

The shared MCP tool contract is versioned independently of the local registry.
Version 1.1.0 adds read-only `frog_lock_list` and write annotations for lock,
claim, status and finish tools. Hosts must honour those annotations; a tool
marked writable must not be advertised as a read-only snapshot. Cross-repository
copies of the shared artifact remain pinned by SHA-256 and must be synced
explicitly.

### Idea schema upgrade and artifact versions

Fresh staging databases use `sql/0005_idea_status.sql`, applied through the
native `sqlite::upgrade_idea_schema` helper. This explicitly rebuilds the owned
task table and schema-version marker in one transaction, preserving task rows,
children, receipts and timestamps. Foreign-key enforcement is restored on both
success and failure, and all foreign keys are checked before commit. Customized
task/schema objects are refused rather than dropped. Existing native servers
upgrade only when explicitly started with `FROG_MODEL_UPGRADE_IDEA=1`; this
setting never upgrades legacy-storage mode. Back up an existing model database
before opting in. The rebuild is native SQLite tooling, not a deployed D1 upgrade.

Current artifact versions after adding idea support: dry-run `20261107-2`,
projection/seed plan `20261107-6`, checkpoint `20261107-7`, simulation report
`20261107-5`. Inventory remains `20261020-3` and the lossless preservation
encoding remains `20261020-5`. Historical reports/checkpoints retain their old
versions; regenerate into a new staging file using the original source rather
than relabelling an old checkpoint. Resume rejects a checkpoint from another
mapping/schema generation. The optional create-state field changes the typed
WIT record, so its package advances to `frog:model@0.2.0`; JSON request defaults
and the existing `frog.model.v1` identifier remain compatible.

**The importer is complete through an explicit apply into a new database**
(`frog-model-migrate apply`, below). Cutover itself (pausing legacy writers and
pointing the server at the applied database) stays a deliberate operator step.
`legacy.rs` is a limited live adapter, using TEMP views and zero-valued read
revisions. It supports create/dependency writes, not legacy claim/finish.
Neither those views nor successful planner builds establish migration parity.

## Available inventory command

```bash
cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- inventory --source /explicit/path/AGENTS.db

cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- inventory --source /explicit/path/AGENTS.db \
  --snapshot /explicit/new/path/legacy-snapshot.db
```

Source selection is mandatory. It opens read-only and takes a consistent
in-memory backup, including committed WAL data. It does not use the limited
legacy adapter or execute model mutations. The optional snapshot destination
must not exist (including symlinks); creation is exclusive and mode 0600 on
Unix. Source contents are never migrated/checkpointed. An unsuccessful write
retains its partial artifact and emits no success manifest. The in-memory
preflight currently limits snapshots to 256 MiB, total rows to one million,
and backup acquisition to 30 seconds; larger sources need a disk-backed
bounded implementation before importing.

Successful command execution means inventory completed, **not** import
approval. Every table is labelled `requires_explicit_mapping`, and
`ready_to_apply` is always false with `full_import_not_implemented`. Integrity
and foreign-key findings add blockers. Virtual/shadow tables require an
explicit adapter and are refused before publishing a snapshot.

JSON includes schema SQL (including defaults), user_version, every table and
column (including generated-column metadata), counts and observed SQLite
storage classes. It includes indexes/triggers/views and internal sequence
tables; it does not print row values. Treat schema defaults as source data.
SHA-256 fingerprints distinguish null/integer/real/text/blob, preserve blob
bytes and duplicate rows, and ignore physical row ordering. Logical digests
include schema and columns; implicit rowids/physical layout remain represented
by the exact snapshot digest. A future apply must verify the snapshot digest
as well as operational mapping/parity; logical equality alone is insufficient.
Set `FROG_MODEL_BUILD_ID` at compile time to record a concrete build revision;
unidentified developer builds are explicitly labelled `unidentified`.

## Available mapping dry run

```bash
cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- dry-run --source /explicit/path/AGENTS.db \
  --snapshot /explicit/new/path/reviewed-source.db
```

The report uses schema `frog.migration-dry-run.v1` and date data version
`20261107-2`; its nested inventory retains `20261020-3`. The original inventory
format remains unchanged. Version checks are artifact-specific; the existing
`data_format::require_current` checks inventory compatibility, not the new dry
run format. This command is a mapping assessment, not destination execution:
`destination_simulated` and `ready_to_apply` remain false.

Every source column gets a candidate destination/rule or an explicit
`field_requires_schema_or_preservation` finding, even for empty tables. Thus
history, file/tag/conflict relations, target/artifact/provider state, aliases,
box/federation data and lock semantics remain visible schema work. Unknown
fields are never silently treated as migrated. Counts of candidate repos/tasks
and dependency edges describe structural candidates, not complete/importable
records; inspect all findings and the inventory's integrity/FK blockers.

The assessment reuses the current Rust planner's validation for core task,
repository and dependency candidates. It reports missing/ambiguous repo
identities, unresolved task repositories, unsupported status/priority, missing
or incorrectly typed fields, incomplete/duplicate provider identity, invalid
timestamps, unsupported dependency relations, self/dangling/duplicate edges
and cycle-or-cycle-blocked nodes. It never invents repo keys from names/paths,
maps `idea`/`blocked` to `todo`, assigns imported work, renews a lease, or
executes target commands. UTC `+00:00` normalization to `Z` is counted without
changing the source; other offsets/unknown instants require an explicit
conversion adapter. Private row titles/paths and metadata values are omitted
from findings; source schema/default SQL remains included in the inventory.

Typed preservation is now exercised by the simulation below. Next implement
the missing operational destination schemas and execute reviewed model mappings,
then prove operational parity before persistent apply/resume or cutover.

## Available disposable preservation simulation

```bash
cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- simulate --source /explicit/path/AGENTS.db \
  --snapshot /explicit/new/path/reviewed-source.db
```

The report is `frog.migration-simulation.v1`, data format `20261107-5`, with
dry-run (`20261107-2`) and inventory (`20261020-3`) nested inside.
`destination_simulated` is true for preservation execution;
`operational_model_populated`, `preservation.operational_parity` and
`ready_to_apply` remain false. A verified preservation archive does not make
unsupported statuses, lease semantics, history or relationship operations work
in the new runtime. The nested assessment still reports those gaps.

The destination is always new and in memory, limited to 512 MiB of SQLite
pages. There is no persistent destination option. It initializes only owned
model schema and imports into the `frog_migration_*` preservation tables
defined in `sql/0003_migration_preservation.sql`. This file is not automatically
applied to existing native/D1 stores. Foreign keys and strict storage types
are enforced. Preservation schema creation and inserts share a transaction;
in-transaction reconciliation failure rolls back both DDL and rows. Source
snapshots and legacy row limits still apply, and total process memory also
includes source, inventory and codec/verifier working buffers.

The envelope retains the exact source snapshot and its fingerprint, schema
SQL as inert text, full column metadata and an ordered sequence of typed binary
rows for every table. No source trigger/view/default DDL is executed in the
destination; a source table named like a model table cannot replace it.
The snapshot preserves physical layout/implicit rowids while row envelopes
preserve semantic values, including unknown fields and duplicate rows.

`preserved_row.rs` encodes each row with the already-published inventory hash
header followed by storage-class name, big-endian u64 byte length and raw
bytes per cell. Null has zero bytes; integers are signed 64-bit big-endian;
real values retain their 64-bit representation; text/blob bytes are distinct
and not UTF-8/JSON-coerced. Column order and count come from retained metadata.
Changing this encoding requires a new artifact version. Integer values larger
than JavaScript's exact-number range remain binary, not JSON numbers.

Verification checks the exact snapshot digest, artifact versions, schema and
column metadata, contiguous archive ordinals, row counts, per-column storage
classes and sorted typed-content fingerprints, plus destination integrity/FKs.
Evidence is emitted only after verification succeeds; it contains hashes and
counts rather than private row contents. The optional `--snapshot` still writes
the source backup only, exclusively, after successful simulation. The archive
itself is discarded with the in-memory destination.

Tests cover the complete shipped legacy schema, populated legacy status/history/
locks/unknown metadata, WAL, large integers, non-UTF-8 text, blobs, generated
columns, WITHOUT ROWID tables, duplicate rows, inert source SQL, tampering,
capacity errors, collisions and transactional rollback.

## Available disposable operational projection

```bash
cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- project --source /explicit/path/AGENTS.db \
  --workspace chosen-workspace --snapshot /explicit/new/path/reviewed-source.db
```

Both source and destination workspace identity must be selected explicitly.
`--workspace` is required by `project` (and the staging commands below);
`project` has no persistent destination option. Its report is
`frog.migration-projection.v1`, data version
`20261107-6`. It nests the current assessment and unchanged inventory formats
with the same lossless preservation encoding. The `simulate` command reports
`20261107-5` and does not populate operational model rows.

`import_plan.rs` owns migration-only typed seed validation and deterministic
SQL plans. It reuses existing model validation for identifiers, titles,
priority, task details and provider identities, plus conservative legacy status
and UTC normalization rules. Plans bind workspace, importer actor, exact source
digest and original seed values into deterministic receipts. The native host
anchors the digest to the verified archive before executing plans. This pure
planner is built for native/WASM but is not exposed as a migration HTTP/MCP/WIT
mutation endpoint; authenticated host execution remains a separate adapter.

Supported data, including the original `idea` state, is actually inserted into `frog_model_repos`,
`frog_model_tasks`, `frog_model_task_details`, `frog_model_provider_items`
and `frog_model_dependencies`. Source `todo`, `in_progress`, `review`,
`published`, `done` and `cancelled` states are preserved directly, without
replaying workflow transitions. Source assignees are preserved; the importer
is not assigned their tasks. Updated/status-observed times remain source
instants rather than the import clock. Empty and null metadata stay distinct.
Repository/source creation times and source identity are retained in owned
provenance tables from `sql/0004_migration_projection.sql`; that schema is
created only for the disposable projection, not applied to existing stores.

Each task receives an explicit **new baseline revision of zero**; provenance
records `source_revision = NULL`. This does not claim the legacy task had
revision zero. Sources with a task `revision` column are refused for task
projection until a revision mapping is defined. No source history is fabricated
as model events, no locks are renewed/acquired, and no target commands run.
Import receipts/provenance are distinct from historical domain events.

Ambiguous repository/task/provider identities are not arbitrarily selected.
Unsupported states (`blocked`), invalid or oversize metadata, invalid
assignee identifiers, bad timestamps and unresolved references produce grouped
skip findings. Counts show exactly how many source repos/tasks/edges were not
projected. Their original rows remain in the verified archive. Supported
dependency edges require both endpoints to be projected. Missing or NULL edge
creation times remain NULL in provenance (owned schema extension
`0006_dependency_observation_time.sql`); they are reported as unknown and do not
prevent restoring the relationship. Invalid non-NULL timestamps are still
refused rather than replaced with an import clock. Cyclic dependency
insertion aborts and rolls back the entire model projection, including its
provenance schema and receipts. The preservation archive remains intact.

Reconciliation compares every imported field, timestamp, assignee, provider
identity, dependency and provenance/receipt to the normalized source seeds;
it checks row counts, FK/integrity and equal source/destination model hashes.
It runs before and after commit. Tests also read imported data through the
existing board/details/provider APIs and exercise revision-checked transitions.
An existing operational destination is never overwritten or replayed into.

`operational_model_populated` reports whether any supported repo/task rows were
inserted, and `model.fields_verified` covers those projected fields only.
`ready_to_apply` and whole-source `preservation.operational_parity` remain false:
leases, additional relationships and unsupported vocabulary still need runtime
contracts. Missing projected dependency edges are explicitly reported;
the disposable result must not be treated as an authoritative readiness view.
Operational apply and resumable cutover require full parity and a writer pause.
Source/destination limits remain the same; source seeds and reconciliation
working buffers require additional process memory.

### Task history (projection `20261130-1`, checkpoint `20261130-2`)

Legacy task history is imported into `frog_model_task_history` (additive
service migration `0007`): every `task_status_history` row and every `event_log`
row that names a task, for the projected tasks. Per task, rows are ordered by
normalized UTC time, then source (status history before the event log at the same
instant), then source row, and numbered `position` from 1. Each row keeps its
legacy `source` and `source_row`, kind, actor, status values, summary, note,
payload and origin box/host. `frog_migration_history_import` (owned migration
schema `0008`) records the source snapshot, mapping version, importer actor and
row count. Reconciliation reads every imported row back and compares a typed
fingerprint with the source rows (`model.history_source_sha256` /
`history_destination_sha256`), checks contiguous positions and the provenance
row, and the checkpoint fingerprint covers the table, so `resume` refuses an
altered history row. Reports carry counts and digests only.

Not imported, reported as findings: history of tasks that were not projected
(`history_task_not_projected`), rows with an invalid timestamp
(`history_timestamp_invalid`) and event-log rows without a task
(`event_without_task_archive_only`; they stay in the preservation archive). On the
2026-11-30 snapshot of the live legacy database: 1,442 history rows imported,
729 skipped because their tasks are not projected yet (mostly repository identity
collisions), 8,055 global events archive-only.

The model reads history with the `task_history` command (WIT `frog:model@0.4.0`,
`GET /v1/workspaces/{ws}/task-history?task=…`, `frog task history SLUG`), paged by
`position`.

### Work state

- **Conflicts** are now a model concept (additive service migration `0009`,
  `frog_model_conflicts`): symmetric, stored once as the ordered pair, created and
  removed with `add_conflict` / `remove_conflict` (WIT 0.4.0, `frog task conflict`
  in model mode), with `task.conflict_added/_removed` events. As in legacy
  `task_next`, a task cannot be claimed while a task it conflicts with is
  `in_progress`, and the board shows it `blocked` with `conflicts` and
  `conflicts_in_progress` lists. The live legacy adapter maps `task_conflicts`
  into the same view. The importer brings legacy conflicts in as canonical pairs
  (both directions merged: earliest time, first given reason), verified by
  fingerprint with provenance in `frog_migration_conflict_import`; self-conflicts
  and pairs with an unprojected task are findings.
- **Assignments**: every `task_assignments` row becomes task history (source
  `legacy.task_assignments`, actor = agent, `{"active": …}`, notes). An active
  assignment that differs from the imported assignee, or several active ones,
  are findings.
- **Locks are never imported as model leases**: a model lease needs a lease id its
  holder knows. An active legacy lock is the finding `active_lock_blocks_cutover`
  (a legacy writer is still working: pause writers and wait for release before a
  cutover snapshot); released locks stay in the archive (`lock_history_archive_only`).

### Identity rules (projection `20261130-3`)

- **One model repository per git identity** (`repo_key`): legacy Frog registered
  subfolders (including `node_modules` packages) and clones of a repository as
  separate rows. All rows with one key become one repository; the shortest path is
  the root and names it; a merged group spans its members' normalized times (a
  single path keeps its seed unchanged); every path is recorded in
  `frog_migration_repo_aliases` (`repository_paths_merged`).
- **Tasks without a repository** go to `legacy:unscoped` ("Unscoped (legacy)"),
  the id the live model already uses (`task_repository_unscoped`).
- **`blocked` becomes `idea`**: the model has no manual block, and `idea` cannot be
  claimed, where `todo` could (`status_blocked_mapped_to_idea`).
- `informs` / `supersedes` dependency relations have no scheduling meaning in the
  model and stay in the archive (`dependency_relation_not_supported`).

On the 2026-11-30 snapshot of the live legacy database every row maps: 38
repositories (167 paths merged), 240 of 240 tasks, 44 dependencies, 20 conflicts,
2,404 history rows; archive-only: 8,055 global events, 269 released locks, 2
relations.

## Explicit apply into a new model database

```bash
frog-model-migrate apply --source /explicit/reviewed-source.db --workspace local \
  --checkpoint /explicit/staging.db --target /explicit/new/model.db
```

`apply` (`frog.migration-apply.v1`, data `20261130-5`) re-verifies the checkpoint
against the reviewed source (`resume`; a changed checkpoint or source is refused and
nothing is written), builds the target with exactly the schema the model server
creates on start, copies every operational `frog_model_*` table in one transaction
(foreign keys checked as a whole), compares per-table typed fingerprints, retitles
the workspace "Imported from legacy Frog", records `frog_migration_applied`, writes
the target exclusively (never an existing file or symlink; mode 0600) and verifies
the persisted file (integrity, foreign keys, schema v2, every table). Sizes are
bounded by the staging limits, so one transaction suffices; larger sources need the
batched variant of phase 4.

The report lists `documented` findings (the rules above, archive-only data) and
`blockers`: every other finding that affects rows, including codes this build does
not know. `ready_for_cutover` is true only without blockers. An active legacy lock
(`active_lock_blocks_cutover`) is always a blocker: pause writers first.

Cutover steps (also in the report): pause every legacy writer and confirm no legacy
lock is active; take a final snapshot; stage, resume and apply on it into a new
target; stop `frog-model`, set `FROG_MODEL_DB_PATH` to the target explicitly, start
it and verify reads; keep snapshot, checkpoint, target and report for rollback.

Verified on the 2026-11-30 snapshot: target verified, no blockers; this branch's
server served it in an isolated network namespace and the CLI read the task list and
a task's 45 history entries.

## Merge into a live model workspace (the cutover path)

The live model already holds model-native work, so cutover merges instead of
replacing (owner policy, 2026-11-30): **the live model stays authoritative for
everything it already has.**

```bash
frog-model-migrate merge --source /explicit/final-legacy-snapshot.db --workspace local \
  --checkpoint /explicit/staging.db --into /explicit/live-model.db --target /explicit/new/model.db
```

`merge` (`frog.migration-merge.v1`, data `20261130-6`) re-verifies the checkpoint,
reads `--into` through a consistent copy (never written), brings the copy to the
server's start-up schema, and adds from the checkpoint:

- repositories and tasks the live workspace does not have, with details and seed
  receipts; a provider identity only when no live task already uses it;
- dependency edges that involve an added task (edges between live tasks are the
  live model's business and are not resurrected);
- conflicts not already present, and all imported task history.

Tasks both sides have are reported in `differences` (status, assignee, priority,
repository; titles flagged only) and never applied. The merge proves, table by
table, that the result equals the live rows plus exactly the planned rows, checks
foreign keys and integrity, writes the target exclusively and verifies the written
file. It refuses a workspace that already holds imported history (merge once).

Rehearsal on 2026-11-30 (live model copy + legacy snapshot): added 89 tasks, 9
repositories, 8 edges, 20 conflicts, 2,404 history rows; kept 151 live tasks and
36 edges; 18 tasks differ (18 status, 7 assignee); live rows unchanged; no blockers.

## Durable staging checkpoints and read-only resume

First capture an explicit source snapshot so later live edits do not change the
input being reviewed. Then stage and resume from that same snapshot:

```bash
cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- inventory --source /explicit/path/AGENTS.db \
  --snapshot /explicit/new/path/reviewed-source.db

cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- stage --source /explicit/path/reviewed-source.db \
  --workspace chosen-workspace --checkpoint /explicit/new/path/staging.db

cargo run --manifest-path rust/frog-model/Cargo.toml --features sqlite \
  --bin frog-model-migrate -- resume --source /explicit/path/reviewed-source.db \
  --workspace chosen-workspace --checkpoint /explicit/path/staging.db
```

The report is `frog.migration-checkpoint.v1`, data version `20261107-7`, nesting
the projection (`20261107-6`). Both commands require explicit source,
workspace and checkpoint arguments. Neither accepts `--snapshot` or an implicit
destination. `stage` runs the existing preservation/projection verification,
adds an owned version/workspace/source marker and writes the database exclusively
with mode 0600 on Unix. Existing files, symlinks and hard-link aliases are never
overwritten. The persisted database is reopened and checked before success is
reported. Failed writes or post-write verification retain the artifact for
inspection and emit no success report; use another new path after investigating.

`resume` is read-only **checkpoint verification**, not interrupted-write recovery
or operational apply. It reconstructs the expected projection from the explicit
source using the current importer, then compares a typed logical fingerprint of
the entire checkpoint, including schema, archive, projected data, provenance,
receipts and version marker. It also checks SQLite integrity and foreign keys.
Committed WAL changes are included. It never trusts the checkpoint's own stored
source digest as an external authority, repairs rows, replays receipts, renews
leases or updates the source/checkpoint. A different source snapshot, workspace,
unsupported format, changed mapping/importer identity or altered checkpoint is
refused. Retain the reviewed source snapshot alongside the checkpoint; resume
does not silently fall back to the embedded snapshot.

`checkpoint_verified` establishes staging fidelity only. `ready_to_apply` and
whole-source operational parity remain false, including when no supported rows
were skipped. Legacy vocabulary, historical events, leases and additional
relationships still need operational contracts before cutover. There is no
backend switch or HTTP/MCP/WIT migration mutation endpoint.

Staging is bounded to **256 MiB and one million rows for the complete checkpoint**,
including preservation envelopes and projected rows, as well as the existing
source limits. These stricter staging limits are checked before writing. Resume
rebuilds an in-memory expected projection and a consistent checkpoint snapshot;
memory includes both databases and hashing/verification buffers. Partial staging
files are not accepted as resumable success artifacts.

## Independent version axes

| Axis | Meaning | Policy |
| --- | --- | --- |
| Data format `20261020-3` | Persisted export/manifest interpretation | Calendar validation, exact support check and explicit upgrade paths |
| `frog.model.v1` | Request/plan API contract | Retain existing identifier while API-compatible |
| `frog:model@0.3.0` | WIT package type/ABI contract | 0.3.0 adds `take-over-task`/`task-takeovers` and typed `model-error` results (`invalid`, `refused`, `storage`, `unsupported-format`); 0.2.0 added the optional initial create state. Every change regenerates bindings explicitly |
| SQL migration numbers | Ordered physical DB changes | Keep existing numbered migration history |
| MCP catalog `1.0.0` | Tool names and input schema compatibility | Version independently of persisted data |

Every new export/manifest must carry `data_format_version` separately from
its API `schema`. Once a date revision is released, its meaning is immutable.
Add another date/revision for changed interpretation. Accept unversioned
legacy input only via an explicitly selected legacy importer. Reject unknown
newer, older or malformed formats before destination writes. Ship explicit
source-to-target upgrade functions and fixtures; never infer upgrades from
date ordering. The version utility does not yet add metadata to existing
SQLite/D1 schemas or export paths.

## Migration phases and gates

### 1. Inventory a consistent source snapshot

The native host opens the source read-only and uses SQLite's backup API for
a consistent snapshot, including committed WAL data. Do not hash/copy only
the live main file while WAL writes continue. Keep the source intact and
record snapshot SHA-256, schema SQL/user_version, migration history, table
and column inventory, row counts, foreign-key/integrity checks and importer
build identity. Treat schema names as untrusted identifiers; quote them.

Inventory every table/column before mapping. Unknown data is a blocking
finding by default. Explicit preservation stores original typed values and
provenance in a namespaced archival envelope; retaining an opaque archive
does not establish operational parity for fields the new runtime needs.
No progress or dry run should contact offline Kali. Obtain its authoritative
snapshot only after it is available and the user resumes that operation.

### 2. Build a deterministic, reviewable mapping

| Legacy domain | Destination requirement / unresolved work |
| --- | --- |
| Workspace/box identities, paths, repo UUIDs, aliases/remotes | Stable identity map, retained aliases and original path/VFS semantics; don't merge equal display names |
| Task slug/ID, title, status, priority, descriptions, why/what/ROI | Preserve stable IDs; map known vocabulary explicitly; archive original values; reject unmapped operational states |
| Assignment, agent/session identity, timestamps | Retain source identity/UTC times and provenance; no fabricated fresh observation time |
| Dependencies, conflicts, tags and file associations | Import all edges and supporting entities; check duplicates, self-edges, orphans and cycles where prohibited |
| Active and historic locks/leases | Preserve owner, scope, lease/fence identifiers and expiry; no implicit renewal or fabricated safe release |
| Task history and event logs | Retain IDs, original ordering/timestamps and actor; keep imported history distinct from new model-generated operation events |
| Targets, units, build results, artifacts and verification | Preserve target definitions/results/receipts and their revision relationship; never relaunch a command during import |
| Provider identities, imports, outbox/cursors | Preserve source/external keys and pending delivery state; prevent duplicate provider dispatch |
| Federation/configuration/other tables | Explicit domain mapping or typed archival preservation plus a documented operational blocker |

The existing model schemas cover only part of this inventory. Extend them
with versioned migrations and pure validated import plans before claiming
full coverage; do not squeeze relations into a task title or arbitrary SQL
escape hatch. Mappings must distinguish null/empty/missing, integer/real/text/
blob values, terminal vs active states, source revisions and synthesized
initial model revisions. Importing a task must not claim it on behalf of the
import operator. Unknown timestamps remain unknown.

### 3. Dry run against a separate destination

Produce a date-versioned manifest containing source fingerprint, importer
build, mapping version, stable identity map, per-domain/table/field counts,
normalizations, preservation locations, errors/warnings, and expected
relation/content digests. Run pure validation and execute plans only against
a disposable destination transaction/database. Report unsupported domains
and ambiguous mappings explicitly. Do not modify the source or selected
runtime backend. A dry run with blocking findings cannot be applied.

### 4. Explicit apply, checkpoint and resume

Apply requires the reviewed manifest/fingerprint and an explicit new target.
Use a single transaction for small imports; for larger imports use staged,
dependency-ordered batches with an atomic per-batch checkpoint and stable
operation IDs derived from manifest/domain/source identity. Record mapping
and source fingerprints with every checkpoint. Repeating a committed batch
must produce the same result; reject a reused ID with different contents.

Resume validates source snapshot, format/mapping/build compatibility and
destination checkpoint before continuing. Never silently overwrite a
different target or resume after the source changed. Failure rolls back the
active batch. Staged data stays unavailable to ordinary writers until the
complete verification gate succeeds.

### 5. Reconcile and cut over deliberately

Verify counts **and** field/relationship content, identity bijections,
referential integrity, event ordering, status/priority distributions,
assignment and lock ownership/expiry, pending provider work and artifact
references. Differential fixtures compare legacy reads and native/edge new
reads after only explicitly documented normalizations. Counts alone miss
lost values and swapped edges.

Cutover requires zero unexplained losses and parity for operationally used
fields. Pause legacy writers, take a final consistent snapshot and repeat
reconciliation (or implement a separately tested change-capture protocol).
Switch backend configuration explicitly after verification. Keep source,
backup, manifest and report available for rollback; never auto-fallback from
an unavailable model service. After new writes begin, rollback needs export/
reconciliation of those writes, not just pointing at the old database.

## Shared Rust and platform contracts

1. Keep deterministic validation, allowed state transitions, dependency rules,
   revision/idempotency checks, lease fencing and mapping/normalization in
   Rust. Reuse the planner instead of duplicating rules in TypeScript.
2. Native host: link the rlib/SQLite adapter or use the existing controlled
   model CLI/HTTP bridge from Python. Preserve explicit backend selection.
3. Edge host: generate TypeScript bindings and component-to-JS glue from WIT.
   Validate exact D1 parameter/result mappings and execute mutation plans
   atomically. A successful WASI component build does not demonstrate that
   Workers runs the component model natively; prove the glue/runtime path in
   a Worker before adopting it. Keep the handwritten core-WASM JSON/pointer
   ABI only as a bounded, fixture-tested transition bridge.
4. Evolve WIT to typed errors (`invalid`, `conflict`, `unsupported-format`,
   `unavailable`) and trusted execution context (actor/workspace, clock,
   operation/revision/fence). Current WIT still returns string errors and
   current SQL uses host database time; those are future contract changes.
   User JSON cannot assert trusted identity or clock. Host authenticates and
   authorizes before planning and executing.
5. Host owns credentials, D1/SQLite/R2, network, subprocesses and telemetry.
   The model never grants permission because a caller supplied an actor ID.
   Telemetry records counters/correlation without private arguments/results.

## Verification and delivery sequence

- Keep shared MCP wire schemas/digest pinned across repositories in CI.
- Native: planner conformance, legacy preservation/refusal, format parser and
  compatibility tests, then importer fixtures for every inventory domain.
- WASM: build both targets and run the same golden request/plan/error fixtures
  through native and generated component bindings; add D1 execution parity.
- Migration: malformed/newer versions; unknown tables/columns; WAL snapshots;
  all supported schema revisions; blobs/nulls; dangling relations; duplicate
  identities; stale revisions/leases; interrupted batches; resume after source
  changes; deterministic reapply; preservation and full-content reconciliation.
- Ship inventory/dry-run and lossless schema support first, explicit apply/
  resume second, cutover tooling only after end-to-end parity. Broader Python
  or TypeScript rewrites follow the working migration, not the reverse.

Current local verification covers native planner/legacy tests and both WASM
build targets. A bounded D1 bridge now validates a plan before converting it to
one `db.batch()` envelope: scalar parameters only, one statement per entry,
bounded statement/SQL/parameter sizes, and native parity tests for the mapped
batch. The D1 bridge does not claim that Workers runs the component model
natively.

Generated TS bindings now exist (`rust/frog-model/edge/`): a WASI-free component
(`wasm32-unknown-unknown` + `wasm-tools component new`, importing only
`frog:model/{types,tracing}`) transpiled by jco into JS glue and `.d.ts`
bindings. `contracts/planner-golden.v2.json` (every WIT 0.3.0 command plus
refusals, recorded from the native planner, errors as `{kind, message}`) is
reproduced exactly by the native planner (`tests/planner_golden.rs`, which also
checks every WIT command has a case and each error's kind), by the generated
bindings in Node and by the same bindings inside workerd (`npm run
worker:test`): the glue runs in a Worker, with core modules imported as compiled
modules, no WASI. WIT 0.3.0 exposes every Rust command (`take-over-task`,
`task-takeovers` were missing from 0.2.0) and returns typed errors: the
`model-error` variant mirrors `frog_model::ErrorKind` and the model server's
`{code, reason}` (`invalid` 400, `refused` 409, `storage` 503,
`unsupported-format` 409). The pure planner only returns `invalid`; hosts that
execute plans use the same type for the rest. jco 1.42 looks imports up by
unversioned names while its `.d.ts` declares versioned ones (the adapter passes
both).

Plans now execute in D1 from the Worker (`rust/frog-model/edge/d1.js`): `mapPlan`
reproduces `d1::map_plan` exactly and `execute` runs each plan as one
`db.batch()`. `contracts/d1-parity.v1.json` (`tests/d1_parity.rs`) carries the
schema, a 30-step scenario with native results and every golden batch; a fresh
local D1 in workerd reproduces all of it (foreign keys enforced, integers bound
faithfully). `edge/host.js` adds the native adapter's checks outside the plan
(foreign keys, schema version, exclusive claim, completion fence with lease
release) as guard statements in the same `db.batch()`, so they are atomic with
the plan; `host_checks` in the parity contract (from `execute_exclusive_claim`,
`execute_verified_finish`, `execute`) is reproduced in D1 step by step, and two
concurrent claims by one actor let exactly one through. Trusted execution context
is in `edge/context.js` and `edge/server.js`: identity from the host's
authenticated principal (never the request body), the native request policy and
strict command validation with serde's messages, reproduced against
`contracts/trusted-context.v1.json` (generated from the native server's
`operation_request` / `read_request`) and exercised over HTTP in workerd. The clock
stays the database's (no command carries time). A full importer remains follow-up
implementation work.
