// Checked execution in D1: the native SQLite adapter's checks outside the plan
// (rust/frog-model/src/sqlite.rs `execute_fenced`), done atomically with the plan.
//
// The native adapter checks inside its write transaction, before running the plan:
//   - foreign-key enforcement and the schema version (always; `idea` needs schema v2),
//   - for claims (`execute_exclusive_claim`): no other unparked work of the actor,
//   - for finishes (`execute_verified_finish`): runner evidence, exact live lease and a
//     fresh verification; after an applied finish it releases that lease.
// D1 has no interactive transactions, and reading in one call then writing in another
// would let two concurrent claims both pass. So each check is a guard statement at the
// head of the SAME db.batch() (one D1 transaction): it raises an SQL error when the check
// fails (abs() of INT64_MIN overflows, evaluated only on the failing branch), which rolls
// the whole batch back. A read-only diagnosis then names the exact native refusal.
import { decodeRow, mapPlan } from "./d1.js";

const P = "frog_model_";
const FAIL = "abs(-9223372036854775807-1)";  // raises "integer overflow" when evaluated

// Conditions, verbatim from sqlite.rs (prefix frog_model_).
const VERSION = `(SELECT version FROM ${P}schema)`;
const VERSION_BAD = `${VERSION} NOT IN (1,2) OR (?1 = 1 AND ${VERSION} != 2)`;
const CLAIM_BLOCKED = `EXISTS(SELECT 1 FROM ${P}tasks t WHERE t.workspace_id=?1 AND t.assignee=?2 AND t.task_id!=?3 AND t.status IN ('in_progress','review','published') AND (NOT EXISTS(SELECT 1 FROM ${P}task_pauses p WHERE p.workspace_id=t.workspace_id AND p.task_id=t.task_id AND p.revision=t.revision AND p.actor=?2) OR (t.repo_id!=(SELECT repo_id FROM ${P}tasks WHERE workspace_id=?1 AND task_id=?3) AND EXISTS(SELECT 1 FROM ${P}locks l WHERE l.workspace_id=t.workspace_id AND l.scope=t.repo_id AND l.owner=?2 AND l.expires_at>unixepoch()))))`;
const FENCE_VALID = `EXISTS(SELECT 1 FROM ${P}tasks t JOIN ${P}locks l ON l.workspace_id=t.workspace_id AND l.scope=t.repo_id JOIN ${P}build_runs b ON b.workspace_id=t.workspace_id AND b.task_id=t.task_id WHERE t.workspace_id=?1 AND t.task_id=?2 AND t.revision=?3 AND t.assignee=?4 AND t.status='published' AND l.owner=?4 AND l.lease_id=?5 AND l.expires_at>unixepoch() AND b.operation_id=?6 AND b.revision=t.revision AND b.target='verify' AND json_extract(b.result,'$.source_identity')=?7 AND json_extract(b.result,'$.items[0].passed')=1)`;
const FENCE_FRESH = `EXISTS(SELECT 1 FROM ${P}verifications WHERE workspace_id=?1 AND task_id=?2 AND revision=?3 AND target='verify' AND passed=1 AND checked_at>=strftime('%Y-%m-%dT%H:%M:%fZ','now','-5 minutes'))`;
const FK_OFF = `(SELECT foreign_keys FROM pragma_foreign_keys) != 1`;

// Native messages and their kinds (frog_model::error_kind).
const REFUSED = {
  fk: ["storage", "foreign-key enforcement is required by this SQL adapter"],
  version: ["storage", "unsupported model schema"],
  idea: ["refused", "idea requires explicit model schema v2 upgrade"],
  claim: ["refused", "explicit pause or handoff of current work is required"],
  evidence: ["refused", "completion requires current runner evidence and exact live lease"],
  fresh: ["refused", "completion verification expired"],
  schema: ["storage", "model schema unavailable"],
};
const failure = ([kind, message]) => ({ error: { kind, message } });

function needsIdeaSchema(command) {
  return (["provider_import", "transition_task"].includes(command.kind) && command.status === "idea")
    || (command.kind === "create_task" && command.initial_status === "idea");
}

/**
 * Execute `plan` (planned for `request`) in D1 with the native adapter's checks.
 * mode: "plain" | "claim" | "finish"; fence (finish): {lease_id, build_operation, source_identity}.
 * Returns {result} (native frog.model-result.v1 shape) or {error: {kind, message}}.
 */
export async function executeChecked(db, request, plan, { mode = "plain", fence } = {}) {
  const { workspace_id: ws, actor, operation_id: op, command } = request;
  if (mode === "claim" && command.kind !== "claim_task") return failure(["invalid", "claim required"]);
  if (mode === "finish" && !(command.kind === "transition_task" && command.status === "done")) return failure(["invalid", "finish fence requires completion"]);
  const batch = mapPlan(plan);
  const idea = needsIdeaSchema(command) ? 1 : 0;
  const guards = [
    db.prepare(`SELECT CASE WHEN ${FK_OFF} THEN ${FAIL} ELSE 0 END`),
    db.prepare(`SELECT CASE WHEN ${VERSION_BAD} THEN ${FAIL} ELSE 0 END`).bind(idea),
  ];
  const fenceParams = mode === "finish" ? [ws, command.task_id, command.expected_revision, actor, fence.lease_id, fence.build_operation, fence.source_identity] : null;
  if (mode === "claim") guards.push(db.prepare(`SELECT CASE WHEN ${CLAIM_BLOCKED} THEN ${FAIL} ELSE 0 END`).bind(ws, actor, command.task_id));
  if (mode === "finish") guards.push(db.prepare(`SELECT CASE WHEN NOT ${FENCE_VALID} OR NOT ${FENCE_FRESH} THEN ${FAIL} ELSE 0 END`).bind(...fenceParams));
  const statements = batch.statements.map((s) => db.prepare(s.sql).bind(...s.params));
  // An applied finish releases the exact lease, in the same transaction (native does the same).
  const after = mode === "finish"
    ? [db.prepare(`DELETE FROM ${P}locks WHERE workspace_id=?1 AND owner=?2 AND lease_id=?3 AND EXISTS(SELECT 1 FROM ${P}operations WHERE workspace_id=?1 AND operation_id=?4 AND status='applied')`).bind(ws, actor, fence.lease_id, op)]
    : [];
  let results;
  try {
    results = await db.batch([...guards, ...statements, ...after]);
  } catch (e) {
    return diagnose(db, String(e?.message ?? e), { idea, mode, ws, actor, command, fenceParams });
  }
  const rows = results[guards.length + statements.length - 1]?.results ?? [];
  return { result: { schema: "frog.model-result.v1", kind: batch.result_kind, items: rows.map(decodeRow) } };
}

// The batch rolled back; find which check failed, in native order, read-only.
async function diagnose(db, message, { idea, mode, ws, actor, command, fenceParams }) {
  const holds = async (sql, ...params) => Boolean((await db.prepare(`SELECT (${sql}) AS v`).bind(...params).first())?.v);
  try {
    if (await holds(FK_OFF)) return failure(REFUSED.fk);
    const version = (await db.prepare(`SELECT version FROM ${P}schema`).first())?.version;
    if (version !== 1 && version !== 2) return failure(REFUSED.version);
    if (idea && version !== 2) return failure(REFUSED.idea);
    if (mode === "claim" && await holds(CLAIM_BLOCKED, ws, actor, command.task_id)) return failure(REFUSED.claim);
    if (mode === "finish") {
      if (!await holds(FENCE_VALID, ...fenceParams)) return failure(REFUSED.evidence);
      if (!await holds(FENCE_FRESH, ...fenceParams.slice(0, 3))) return failure(REFUSED.fresh);
    }
  } catch (e) {
    if (/no such table: frog_model_schema/.test(String(e?.message))) return failure(REFUSED.schema);
  }
  if (/no such table: frog_model_schema/.test(message)) return failure(REFUSED.schema);
  return { error: { kind: "storage", message } };  // not a check: a real store failure
}
