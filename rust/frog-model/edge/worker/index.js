// The generated component glue in a Worker: core modules arrive as compiled
// WebAssembly.Module imports (no fetch, no fs, no WASI), the planner runs per request.
import { instantiate } from "../generated/frog-model.js";
import core from "../generated/frog-model.core.wasm";
import core2 from "../generated/frog-model.core2.wasm";
import core3 from "../generated/frog-model.core3.wasm";
import golden from "../../../../contracts/planner-golden.v1.json";
import { loadPlanner } from "../planner.js";

const modules = { "frog-model.core.wasm": core, "frog-model.core2.wasm": core2, "frog-model.core3.wasm": core3 };
let planner;
// Key order differs (the golden file is sorted); compare values, not text.
const canonical = (v) => Array.isArray(v) ? v.map(canonical)
  : v && typeof v === "object" ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, canonical(v[k])])) : v;
const same = (a, b) => JSON.stringify(canonical(a)) === JSON.stringify(canonical(b));

export default {
  async fetch(request) {
    planner ??= await loadPlanner(instantiate, (path) => modules[path]);
    const url = new URL(request.url);
    if (url.pathname === "/plan" && request.method === "POST") return Response.json(planner.plan(await request.json()));
    if (url.pathname === "/golden") {
      const results = golden.cases.map((c) => {
        const got = planner.plan(c.request);
        const want = "plan" in c ? { ok: true, plan: c.plan } : { ok: false, error: c.error };
        return { name: c.name, same: same(got, want) };
      });
      return Response.json({ runtime: navigator.userAgent, cases: results.length, failed: results.filter((r) => !r.same).map((r) => r.name) });
    }
    return new Response("POST /plan, GET /golden\n", { status: 404 });
  },
};
