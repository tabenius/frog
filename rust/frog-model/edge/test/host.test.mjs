// executeChecked without a real D1: refusals before any batch, and the batch layout
// (guards first, the plan, then the lease release for an applied finish). The real D1
// replay against native is `npm run worker:test` (/host-checks).
import assert from "node:assert/strict";
import test from "node:test";
import { executeChecked } from "../host.js";

function fakeDb() {
  const batches = [];
  return {
    batches,
    prepare: (sql) => { const s = { sql, params: [], bind: (...p) => ({ ...s, params: p }) }; return s; },
    batch: async (statements) => { batches.push(statements); return statements.map((s, i) => ({ results: i === statements.length - 1 ? [] : [{ status: "applied" }] })); },
  };
}
const plan = { schema: "frog.model.v1", read_only: false, result_kind: "mutation", statements: [{ sql: "UPDATE frog_model_tasks SET x=?1", params: ["v"] }, { sql: "SELECT ?1 AS status", params: ["applied"] }] };
const request = (command) => ({ workspace_id: "w", actor: "a", operation_id: "op", command });

test("modes are checked before touching D1", async () => {
  const db = fakeDb();
  assert.deepEqual(await executeChecked(db, request({ kind: "board" }), plan, { mode: "claim" }), { error: { kind: "invalid", message: "claim required" } });
  assert.deepEqual(await executeChecked(db, request({ kind: "transition_task", task_id: "t", expected_revision: 1, status: "review" }), plan, { mode: "finish", fence: {} }),
    { error: { kind: "invalid", message: "finish fence requires completion" } });
  assert.equal(db.batches.length, 0);
});

test("one batch: guards, plan, lease release; the result is the plan's last statement", async () => {
  const db = fakeDb();
  const r = await executeChecked(db, request({ kind: "transition_task", task_id: "t", expected_revision: 3, status: "done" }), plan,
    { mode: "finish", fence: { lease_id: "L", build_operation: "b", source_identity: "s" } });
  assert.equal(db.batches.length, 1);
  const sqls = db.batches[0].map((s) => s.sql);
  assert.match(sqls[0], /pragma_foreign_keys/);
  assert.match(sqls[1], /frog_model_schema/);
  assert.match(sqls[2], /build_runs/);  // the completion fence
  assert.deepEqual(sqls.slice(3, 5), plan.statements.map((s) => s.sql));
  assert.match(sqls[5], /^DELETE FROM frog_model_locks/);
  assert.deepEqual(db.batches[0][5].params, ["w", "a", "L", "op"]);  // workspace, actor, exact lease, this operation
  assert.deepEqual(r, { result: { schema: "frog.model-result.v1", kind: "mutation", items: [{ status: "applied" }] } });
});

test("an idea needs schema v2: the version guard is told so", async () => {
  const db = fakeDb();
  await executeChecked(db, request({ kind: "create_task", repo_id: "r", task_id: "t", title: "T", priority: 1, initial_status: "idea" }), plan);
  assert.deepEqual(db.batches[0][1].params, [1]);
  await executeChecked(db, request({ kind: "create_task", repo_id: "r", task_id: "t", title: "T", priority: 1, initial_status: "todo" }), plan);
  assert.deepEqual(db.batches[1][1].params, [0]);
});
