// Every golden case (contracts/planner-golden.v2.json, made by the native planner)
// through the generated component bindings, in Node. Run `npm run build` first.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { instantiate } from "../generated/frog-model.js";
import { loadPlanner } from "../planner.js";

const golden = JSON.parse(await readFile(new URL("../../../../contracts/planner-golden.v2.json", import.meta.url)));
const counters = [];
const planner = await loadPlanner(instantiate,
  async (path) => WebAssembly.compile(await readFile(new URL(`../generated/${path}`, import.meta.url))),
  { counter: (name, value) => counters.push([name, value]) });

for (const c of golden.cases) {
  test(`generated bindings: ${c.name}`, () => {
    const result = planner.plan(c.request);
    if ("plan" in c) assert.deepEqual(result, { ok: true, plan: c.plan });
    else assert.deepEqual(result, { ok: false, error: c.error });
  });
}

test("golden covers the takeover commands new in WIT 0.3.0", () => {
  const kinds = new Set(golden.cases.map((c) => c.request.command.kind));
  assert.ok(kinds.has("take_over_task") && kinds.has("task_takeovers"));
  assert.equal(golden.wit, "frog:model@0.4.0");
});

test("errors are typed", () => {
  const result = planner.plan({ workspace_id: "w", actor: "a", operation_id: "o", command: { kind: "claim_task", task_id: "has space", expected_revision: 0 } });
  assert.deepEqual(result, { ok: false, error: { kind: "invalid", message: "IDs must be 1-120 ASCII identifier characters" } });
});
