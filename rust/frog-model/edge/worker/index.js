// The generated component glue in a Worker: core modules arrive as compiled
// WebAssembly.Module imports (no fetch, no fs, no WASI), the planner runs per request.
import { instantiate } from "../generated/frog-model.js";
import core from "../generated/frog-model.core.wasm";
import core2 from "../generated/frog-model.core2.wasm";
import core3 from "../generated/frog-model.core3.wasm";
import golden from "../../../../contracts/planner-golden.v2.json";
import parity from "../../../../contracts/d1-parity.v1.json";
import { execute, mapPlan } from "../d1.js";
import { executeChecked } from "../host.js";
import { createModelHandler } from "../server.js";
import { loadPlanner } from "../planner.js";

const modules = { "frog-model.core.wasm": core, "frog-model.core2.wasm": core2, "frog-model.core3.wasm": core3 };
let planner;
// Key order differs (the golden file is sorted); compare values, not text.
const canonical = (v) => Array.isArray(v) ? v.map(canonical)
  : v && typeof v === "object" ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, canonical(v[k])])) : v;
const same = (a, b) => JSON.stringify(canonical(a)) === JSON.stringify(canonical(b));

// Database-clock fields differ per run; contracts/d1-parity.v1.json normalizes them too.
const normalize = (v) => Array.isArray(v) ? v.map(normalize)
  : v && typeof v === "object" ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, (k.endsWith("_at")) && x !== null ? "<time>" : normalize(x)]))
  : v;

// Replay the native scenario in D1: schema and seed, then every step through the generated
// planner, mapPlan and one db.batch(); each normalized result must equal native.
async function d1Parity(db) {
  if (await db.prepare("SELECT 1 FROM sqlite_master WHERE name='frog_model_schema'").first()) {
    return { error: "D1 is not empty: run with a fresh --persist-to directory" };
  }
  await db.batch(parity.schema.map((sql) => db.prepare(sql)));
  await db.batch([...parity.seed.map((s) => db.prepare(s.sql).bind(...s.params)), db.prepare(parity.workspace.sql)]);
  const mismatches = [];
  for (const [i, step] of parity.scenario.entries()) {
    const planned = planner.plan(step.request);
    let got;
    if (!planned.ok) got = { error: planned.error };
    else {
      try { got = { result: normalize(await execute(db, mapPlan(planned.plan))) }; }
      catch (e) { got = { error: { kind: "storage", message: String(e.message) } }; }
    }
    if (!same(got, step.native)) mismatches.push({ step: i, kind: step.request.command.kind, want: step.native, got });
  }
  const batchMismatches = parity.batches.filter((b) => !same(mapPlan(b.plan), b.batch)).map((b) => b.name);
  const fk = await db.prepare("PRAGMA foreign_keys").first();
  return { steps: parity.scenario.length, mismatches, batches: parity.batches.length, batchMismatches, foreign_keys: fk };
}

// The host-check scenario on its own fresh D1: claims, the completion fence and schema
// versions through executeChecked; raw `sql` steps set up the same state as natively.
async function hostChecks(db) {
  if (await db.prepare("SELECT 1 FROM sqlite_master WHERE name='frog_model_schema'").first()) return { error: "D1 is not empty" };
  await db.batch(parity.schema.map((sql) => db.prepare(sql)));
  await db.batch([...parity.seed.map((s) => db.prepare(s.sql).bind(...s.params)), db.prepare(parity.workspace.sql)]);
  const mismatches = [];
  let checked = 0;
  for (const [i, step] of parity.host_checks.entries()) {
    if (step.sql) { await db.batch(step.sql.split(";").map((s) => s.trim()).filter(Boolean).map((s) => db.prepare(s))); continue; }
    const planned = planner.plan(step.request);
    const got = planned.ok ? await executeChecked(db, step.request, planned.plan, { mode: step.mode, fence: step.fence }) : { error: planned.error };
    const norm = got.result ? { result: normalize(got.result) } : got;
    checked++;
    if (!same(norm, step.native)) mismatches.push({ step: i, mode: step.mode, kind: step.request.command.kind, want: step.native, got: norm });
  }
  // Concurrency: one actor claims two tasks at the same time; the in-batch guard must
  // let exactly one through (the native adapter proves the same with threads).
  const req = (op, command) => ({ workspace_id: "alpha", actor: "carol", operation_id: op, command });
  for (const [op, command] of [["c-x", { kind: "create_task", repo_id: "repo", task_id: "x", title: "X", priority: 1, initial_status: "todo" }],
    ["c-y", { kind: "create_task", repo_id: "repo", task_id: "y", title: "Y", priority: 1, initial_status: "todo" }]]) {
    await executeChecked(db, req(op, command), planner.plan(req(op, command)).plan);
  }
  const claim = (task) => { const r = req(`claim-${task}`, { kind: "claim_task", task_id: task, expected_revision: 0 }); return executeChecked(db, r, planner.plan(r).plan, { mode: "claim" }); };
  const both = await Promise.all([claim("x"), claim("y")]);
  const applied = both.filter((r) => r.result?.items?.[0]?.status === "applied").length;
  const refused = both.filter((r) => r.error?.kind === "refused").length;
  const assigned = (await db.prepare("SELECT COUNT(*) AS n FROM frog_model_tasks WHERE workspace_id='alpha' AND assignee='carol'").first()).n;
  return { steps: checked, mismatches, concurrent: { applied, refused, assigned } };
}

// Local proof principals only: the token names who acts. A real host authenticates
// (e.g. Cloudflare Access) and maps the identity to workspace roles the same way.
const PRINCIPALS = {
  "Bearer alice-token": { actor: "alice", workspaces: { alpha: "write" } },
  "Bearer bob-token": { actor: "bob", workspaces: { alpha: "write" } },
  "Bearer reader-token": { actor: "reader", workspaces: { alpha: "read" } },
};
const authenticate = (request) => PRINCIPALS[request.headers.get("Authorization")] ?? null;

async function httpSetup(db) {
  if (await db.prepare("SELECT 1 FROM sqlite_master WHERE name='frog_model_schema'").first()) return { error: "D1 is not empty" };
  await db.batch(parity.schema.map((sql) => db.prepare(sql)));
  await db.batch([...parity.seed.map((s) => db.prepare(s.sql).bind(...s.params)), db.prepare(parity.workspace.sql)]);
  return { ok: true };
}

export default {
  async fetch(request, env) {
    planner ??= await loadPlanner(instantiate, (path) => modules[path]);
    const url = new URL(request.url);
    if (url.pathname === "/plan" && request.method === "POST") return Response.json(planner.plan(await request.json()));
    if (url.pathname === "/d1-parity" && request.method === "POST") return Response.json(await d1Parity(env.DB));
    if (url.pathname === "/host-checks" && request.method === "POST") return Response.json(await hostChecks(env.HOST));
    if (url.pathname === "/http-setup" && request.method === "POST") return Response.json(await httpSetup(env.HTTP));
    if (url.pathname === "/health" || url.pathname.startsWith("/v1/")) return createModelHandler({ db: env.HTTP, planner, authenticate })(request);
    if (url.pathname === "/golden") {
      const results = golden.cases.map((c) => {
        const got = planner.plan(c.request);
        const want = "plan" in c ? { ok: true, plan: c.plan } : { ok: false, error: c.error };
        return { name: c.name, same: same(got, want) };
      });
      return Response.json({ runtime: navigator.userAgent, cases: results.length, failed: results.filter((r) => !r.same).map((r) => r.name) });
    }
    return new Response("POST /plan, GET /golden, POST /d1-parity\n", { status: 404 });
  },
};
