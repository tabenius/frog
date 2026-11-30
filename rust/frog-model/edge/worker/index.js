// The generated component glue in a Worker: core modules arrive as compiled
// WebAssembly.Module imports (no fetch, no fs, no WASI), the planner runs per request.
import { instantiate } from "../generated/frog-model.js";
import core from "../generated/frog-model.core.wasm";
import core2 from "../generated/frog-model.core2.wasm";
import core3 from "../generated/frog-model.core3.wasm";
import golden from "../../../../contracts/planner-golden.v2.json";
import parity from "../../../../contracts/d1-parity.v1.json";
import { execute, mapPlan } from "../d1.js";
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

export default {
  async fetch(request, env) {
    planner ??= await loadPlanner(instantiate, (path) => modules[path]);
    const url = new URL(request.url);
    if (url.pathname === "/plan" && request.method === "POST") return Response.json(planner.plan(await request.json()));
    if (url.pathname === "/d1-parity" && request.method === "POST") return Response.json(await d1Parity(env.DB));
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
