// Every golden case (contracts/planner-golden.v1.json, made by the native planner)
// through the generated component bindings, in Node. Run `npm run build` first.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { instantiate } from "../generated/frog-model.js";
import { loadPlanner, UNSUPPORTED, UnsupportedCommand } from "../planner.js";

const golden = JSON.parse(await readFile(new URL("../../../../contracts/planner-golden.v1.json", import.meta.url)));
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

test("golden covers every WIT command", () => {
  const kinds = new Set(golden.cases.map((c) => c.request.command.kind));
  for (const kind of ["register_repo", "create_task", "claim_task", "transition_task", "cancel_task", "add_dependency", "remove_dependency",
    "describe_task", "board", "repositories", "events", "edit_task", "edit_task_fields", "task_details", "provider_import", "provider_outbox",
    "record_verification", "verifications", "acquire_lock", "release_lock", "locks"]) assert.ok(kinds.has(kind), kind);
});

test("commands missing from WIT 0.2.0 are refused, not mis-planned", () => {
  for (const kind of UNSUPPORTED) {
    assert.throws(() => planner.plan({ workspace_id: "w", actor: "a", operation_id: "o", command: { kind, task_id: "t" } }), UnsupportedCommand);
  }
});
