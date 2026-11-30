// mapPlan against Rust d1::map_plan (contracts/d1-parity.v1.json) and its refusals;
// execute() shape with a stand-in D1. The real D1 replay is `npm run worker:test`.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { BATCH_SCHEMA, D1MappingError, execute, mapPlan, MAX_SQL_BYTES } from "../d1.js";

const parity = JSON.parse(await readFile(new URL("../../../../contracts/d1-parity.v1.json", import.meta.url)));
const plan = (statements, extra = {}) => ({ schema: "frog.model.v1", read_only: false, result_kind: "mutation", statements, ...extra });

test("mapPlan produces exactly the Rust batches", () => {
  assert.ok(parity.batches.length >= 20);
  for (const b of parity.batches) assert.deepEqual(mapPlan(b.plan), b.batch, b.name);
});

test("mapPlan refuses what D1 cannot run faithfully", () => {
  const refuse = (p, message) => assert.throws(() => mapPlan(p), (e) => e instanceof D1MappingError && e.message === message);
  refuse(plan([{ sql: "SELECT 1; DROP TABLE x", params: [] }]), "statement 0 is not a single D1 statement");
  refuse(plan([{ sql: "   ", params: [] }]), "statement 0 is empty");
  refuse(plan([{ sql: "SELECT ?1", params: [1.5] }]), "statement 0 has a non-integer D1 parameter");
  refuse(plan([{ sql: "SELECT ?1", params: [{ a: 1 }] }]), "statement 0 has an unsupported D1 parameter type");
  refuse(plan([], { schema: "other.v9" }), "unsupported plan schema other.v9");
  refuse(plan(Array.from({ length: 129 }, () => ({ sql: "SELECT 1", params: [] }))), "D1 batch exceeds 128 statements: 129");
  // Sizes are UTF-8 bytes, as in Rust: 9000 "é" is 18000 bytes although only 9000 characters.
  refuse(plan([{ sql: `SELECT '${"é".repeat(9000)}'`, params: [] }]), `statement 0 SQL exceeds ${MAX_SQL_BYTES} bytes`);
  assert.doesNotThrow(() => mapPlan(plan([{ sql: `SELECT '${"é".repeat(8000)}'`, params: [] }])));
});

test("execute runs one db.batch and shapes the result like native", async () => {
  const calls = [];
  const db = {
    prepare: (sql) => ({ bind: (...params) => ({ sql, params }) }),
    batch: async (statements) => { calls.push(statements); return statements.map((s, i) => ({ results: i === statements.length - 1 ? [{ id: "one", dependencies: '["two"]', blocks: "[]" }] : [] })); },
  };
  const batch = { schema: BATCH_SCHEMA, plan_schema: "frog.model.v1", result_kind: "task", read_only: true,
    statements: [{ sql: "SELECT 1", params: [] }, { sql: "SELECT ?1", params: ["x"] }] };
  const result = await execute(db, batch);
  assert.equal(calls.length, 1);  // one atomic batch, never split
  assert.deepEqual(calls[0], [{ sql: "SELECT 1", params: [] }, { sql: "SELECT ?1", params: ["x"] }]);
  assert.deepEqual(result, { schema: "frog.model-result.v1", kind: "task", items: [{ id: "one", dependencies: ["two"], blocks: [] }] });
});
