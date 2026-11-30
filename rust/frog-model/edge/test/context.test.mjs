// The edge's trusted context against the native server's request policy
// (contracts/trusted-context.v1.json) and the command table against wit/model.wit.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { COMMANDS, ContextError, TASK_EDIT_FIELDS, readRequest, trustedRequest } from "../context.js";

const contract = JSON.parse(await readFile(new URL("../../../../contracts/trusted-context.v1.json", import.meta.url)));
const principal = { actor: contract.principal, workspaces: { alpha: "write" } };
const canonical = (v) => Array.isArray(v) ? v.map(canonical) : v && typeof v === "object" ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, canonical(v[k])])) : v;
const outcome = (fn) => { try { return { request: fn() }; } catch (e) { if (e instanceof ContextError) return { error: e.message }; throw e; } };

for (const c of contract.operations) {
  test(`operation ${JSON.stringify(c.body).slice(0, 70)}`, () => {
    assert.deepEqual(canonical(outcome(() => trustedRequest(principal, "alpha", c.body, { allowTakeover: c.allow_takeover }))), canonical(c.native));
  });
}
for (const c of contract.reads) {
  test(`read ${c.resource} ${JSON.stringify(c.query)}`, () => {
    assert.deepEqual(canonical(outcome(() => readRequest(principal, "alpha", c.resource, c.query))), canonical(c.native));
  });
}

test("identity comes from the principal, never the body", () => {
  const r = trustedRequest({ actor: "carol", workspaces: { alpha: "write" } }, "alpha",
    { operation_id: "o", actor: "mallory", workspace_id: "beta", command: { kind: "claim_task", task_id: "t", expected_revision: 0 } });
  assert.equal(r.actor, "carol");
  assert.equal(r.workspace_id, "alpha");
});

test("roles: unknown workspace 404, read role may not write, but may read", () => {
  const reader = { actor: "r", workspaces: { alpha: "read" } };
  const body = { operation_id: "o", command: { kind: "claim_task", task_id: "t", expected_revision: 0 } };
  assert.throws(() => trustedRequest(reader, "beta", body), (e) => e.status === 404 && e.code === "not_found");
  assert.throws(() => trustedRequest(reader, "alpha", body), (e) => e.status === 403 && e.code === "forbidden");
  assert.equal(readRequest(reader, "alpha", "board", {}).actor, "r");
  assert.throws(() => readRequest(reader, "beta", "board", {}), (e) => e.status === 404);
});

test("the command table matches wit/model.wit", async () => {
  const wit = await readFile(new URL("../../wit/model.wit", import.meta.url), "utf8");
  const records = Object.fromEntries([...wit.matchAll(/record ([a-z-]+) \{([^}]*)\}/g)].map(([, name, body]) =>
    [name, body.split(",").map((f) => f.trim()).filter(Boolean).map((f) => f.split(":").map((x) => x.trim()))]));
  const witType = (t) => ({ string: "str", u8: "u8", u32: "u32", bool: "bool", "task-edit-fields": "fields" }[t.replace(/^option<(.+)>$/, "$1")] + (t.startsWith("option<") ? "?" : ""));
  const variant = wit.slice(wit.indexOf("variant command {") + 17);
  const cases = variant.slice(0, variant.indexOf("}")).split(",").map((c) => c.trim()).filter(Boolean).map((c) => c.match(/^([a-z-]+)\(([a-z0-9-]+)\)$/).slice(1));
  assert.deepEqual(cases.map(([k]) => k.replace(/-/g, "_")).sort(), Object.keys(COMMANDS).sort());
  const scalar = { describe_task: [["task_id", "str"]], task_details: [["task_id", "str"]], verifications: [["task_id", "str"]], repositories: [["limit", "u32"]] };
  for (const [tag, payload] of cases) {
    const kind = tag.replace(/-/g, "_");
    const fields = records[payload] ? records[payload].map(([n, t]) => [n.replace(/-/g, "_"), witType(t)]) : scalar[kind];
    assert.deepEqual(COMMANDS[kind], fields, kind);
  }
  assert.deepEqual(records["task-edit-fields"].map(([n, t]) => [n.replace(/-/g, "_"), witType(t)]), TASK_EDIT_FIELDS);
});
