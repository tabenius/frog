// The native model server's HTTP API (rust/frog-model/src/bin/server.rs) for an edge host:
//   GET  /health
//   POST /v1/workspaces/{workspace}/operations   {operation_id, command}
//   GET  /v1/workspaces/{workspace}/{board|repositories|events|tasks|task-details|
//        task-takeovers|task-history|provider-outbox|verifications|locks|work-policy}
// Identity is trusted context: `authenticate(request)` (the host's: Cloudflare Access,
// a token map, ...) returns a principal {actor, workspaces: {[id]: "read" | "write"}} or
// null; the body never supplies it. Claims run with the exclusive-claim check. The
// runner-only routes (verify, finish, work-handoff) need the native build runner and are
// not offered here (501).
import { ContextError, readRequest, trustedRequest } from "./context.js";
import { executeChecked } from "./host.js";

const MAX_BODY = 16384;
const STATUS = { invalid: 400, refused: 409, "unsupported-format": 409, storage: 503 };
const json = (status, value) => Response.json(value, { status, headers: { "Cache-Control": "no-store" } });
const failure = (kind, reason) => json(STATUS[kind] ?? 503, { error: kind === "storage" ? "storage operation failed" : reason, code: kind, reason });

export function createModelHandler({ db, planner, authenticate, allowTakeover = false }) {
  async function run(request, mode) {
    const planned = planner.plan(request);
    if (!planned.ok) return failure(planned.error.kind, planned.error.message);
    const outcome = await executeChecked(db, request, planned.plan, { mode });
    if (outcome.error) return failure(outcome.error.kind, outcome.error.message);
    const conflict = outcome.result.items.some((item) => item.status === "conflict" || item.status === "idempotency_conflict");
    return json(conflict ? 409 : 200, outcome.result);
  }

  return async function handle(request) {
    const url = new URL(request.url);
    if (url.pathname === "/health") return json(200, { schema: "frog.model.v1", ok: true });
    const principal = await authenticate(request);
    if (!principal) return json(401, { error: "unauthorized" });
    const path = url.pathname.split("/");
    if (path.length !== 5 || path[1] !== "v1" || path[2] !== "workspaces") return json(404, { error: "unknown route" });
    const [workspace, resource] = [decodeURIComponent(path[3]), path[4]];
    try {
      if (request.method === "GET" && resource === "work-policy") {
        readRequest(principal, workspace, "repositories", {});  // the principal must know the workspace
        return json(200, { schema: "frog.model-result.v1", kind: "work_policy", items: [{ explicit_parking: true }] });
      }
      if (request.method === "POST" && ["verify", "finish", "work-handoff"].includes(resource)) {
        return json(501, { error: "the build runner is not available on this host", code: "unsupported", reason: `${resource} needs the native build runner` });
      }
      if (request.method === "POST" && resource === "operations") {
        const text = await request.text();
        if (new TextEncoder().encode(text).length > MAX_BODY) return json(413, { error: "body limit" });
        let body;
        try { body = JSON.parse(text); } catch { return json(400, { error: "invalid JSON", code: "invalid", reason: "invalid JSON" }); }
        const req = trustedRequest(principal, workspace, body, { allowTakeover });
        return run(req, req.command.kind === "claim_task" ? "claim" : "plain");
      }
      if (request.method === "GET") return run(readRequest(principal, workspace, resource, Object.fromEntries(url.searchParams)), "plain");
      return json(400, { error: "unsupported method", code: "invalid", reason: "unsupported method" });
    } catch (e) {
      if (e instanceof ContextError) return json(e.status, { error: e.message, code: e.code, reason: e.message });
      throw e;
    }
  };
}
