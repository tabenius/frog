// Starts the proof Worker under local workerd (wrangler dev) and requires every golden
// case to match the native planner there too. Run `npm run build` first.
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const port = 18788;

// The model API over HTTP with trusted context (edge/server.js) on a fresh D1.
async function httpChecks(base) {
  const results = [];
  const call = async (method, path, token, body) => {
    const r = await fetch(base + path, { method, headers: { ...(token ? { Authorization: `Bearer ${token}-token` } : {}), "Content-Type": "application/json" },
      body: body === undefined ? undefined : typeof body === "string" ? body : JSON.stringify(body) });
    return { status: r.status, body: await r.json() };
  };
  const op = (id, command, extra = {}) => ({ operation_id: id, command, ...extra });
  const check = (name, got, ok) => results.push({ name, ok: Boolean(ok(got)), got });
  check("health without credentials", await call("GET", "/health"), (r) => r.status === 200 && r.body.ok);
  check("no credentials → 401", await call("GET", "/v1/workspaces/alpha/board"), (r) => r.status === 401);
  check("unknown token → 401", await call("GET", "/v1/workspaces/alpha/board", "mallory"), (r) => r.status === 401);
  await fetch(base + "/http-setup", { method: "POST" });
  check("alice registers a repo", await call("POST", "/v1/workspaces/alpha/operations", "alice", op("r1", { kind: "register_repo", repo_id: "repo", title: "Repo" })), (r) => r.status === 200 && r.body.items[0].status === "applied");
  for (const t of ["t1", "t2"]) await call("POST", "/v1/workspaces/alpha/operations", "alice", op(`c-${t}`, { kind: "create_task", repo_id: "repo", task_id: t, title: t, priority: 1, initial_status: "todo" }));
  check("a reader may not write → 403", await call("POST", "/v1/workspaces/alpha/operations", "reader", op("x1", { kind: "create_task", repo_id: "repo", task_id: "t9", title: "x", priority: 1 })), (r) => r.status === 403 && r.body.code === "forbidden");
  check("a reader may read", await call("GET", "/v1/workspaces/alpha/board", "reader"), (r) => r.status === 200 && r.body.items.length === 2);
  check("another workspace → 404", await call("GET", "/v1/workspaces/beta/board", "alice"), (r) => r.status === 404 && r.body.code === "not_found");
  await call("POST", "/v1/workspaces/alpha/operations", "bob", op("l1", { kind: "acquire_lock", scope: "repo", lease_id: "lease-b", ttl_seconds: 600 }));
  check("bob claims, claiming in the body to be alice", await call("POST", "/v1/workspaces/alpha/operations", "bob",
    op("b-claim-t1", { kind: "claim_task", task_id: "t1", expected_revision: 0 }, { actor: "alice", workspace_id: "beta" })), (r) => r.status === 200 && r.body.items[0].status === "applied");
  check("…and the task is bob's, not alice's", await call("GET", "/v1/workspaces/alpha/tasks?task=t1", "alice"), (r) => r.body.items[0].assignee === "bob");
  check("bob's second claim is refused (unparked work) → 409", await call("POST", "/v1/workspaces/alpha/operations", "bob", op("b-claim-t2", { kind: "claim_task", task_id: "t2", expected_revision: 0 })),
    (r) => r.status === 409 && r.body.code === "refused" && r.body.reason === "explicit pause or handoff of current work is required");
  check("completion only via the fenced finish → 400", await call("POST", "/v1/workspaces/alpha/operations", "bob", op("d1", { kind: "transition_task", task_id: "t1", expected_revision: 1, status: "done" })),
    (r) => r.status === 400 && r.body.reason === "completion requires the fenced finish endpoint");
  check("receipts only from the runner → 400", await call("POST", "/v1/workspaces/alpha/operations", "bob", op("v1", { kind: "record_verification", task_id: "t1", expected_revision: 1, target: "verify", passed: true })),
    (r) => r.status === 400 && r.body.reason === "verification receipts may only be written by the server runner");
  check("takeover disabled on this host → 400", await call("POST", "/v1/workspaces/alpha/operations", "alice", op("to1", { kind: "take_over_task", task_id: "t1", expected_revision: 1, expected_assignee: "bob", lease_id: "l", reason: "r" })),
    (r) => r.status === 400 && r.body.reason === "administrative takeover is disabled on this host");
  check("unknown command field → 400 with serde's message", await call("POST", "/v1/workspaces/alpha/operations", "alice", op("u1", { kind: "claim_task", task_id: "t2", expected_revision: 0, actor: "bob" })),
    (r) => r.status === 400 && r.body.reason === "unknown field `actor`, expected `task_id` or `expected_revision`");
  check("operation id reused for another request → 409", await call("POST", "/v1/workspaces/alpha/operations", "alice", op("r1", { kind: "register_repo", repo_id: "other", title: "Other" })),
    (r) => r.status === 409 && r.body.items[0].status === "idempotency_conflict");
  check("stale revision → 409 conflict", await call("POST", "/v1/workspaces/alpha/operations", "alice", op("e1", { kind: "edit_task", task_id: "t2", expected_revision: 7, title: "late", priority: null })),
    (r) => r.status === 409 && r.body.items[0].status === "conflict");
  check("invalid JSON → 400", await call("POST", "/v1/workspaces/alpha/operations", "alice", "{nope"), (r) => r.status === 400 && r.body.code === "invalid");
  check("runner routes are not offered → 501", await call("POST", "/v1/workspaces/alpha/finish", "alice", {}), (r) => r.status === 501);
  check("the lease is owned by who authenticated", await call("GET", "/v1/workspaces/alpha/locks", "alice"), (r) => r.status === 200 && r.body.items[0].owner === "bob");
  return results;
}
const persist = mkdtempSync(join(tmpdir(), "frog-d1-"));  // a fresh, empty local D1 every run
const dev = spawn("npx", ["--no-install", "wrangler", "dev", "--config", "worker/wrangler.jsonc", "--ip", "127.0.0.1", "--port", String(port),
  "--show-interactive-dev-session=false", "--persist-to", persist], { cwd: new URL("..", import.meta.url), env: { ...process.env, WRANGLER_SEND_METRICS: "false", CI: "1" }, detached: true });
let log = "";
dev.stdout.on("data", (d) => { log += d; });
dev.stderr.on("data", (d) => { log += d; });
let code = 1;
try {
  let report;
  for (let i = 0; i < 60 && !report; i++) {
    await sleep(1000);
    report = await fetch(`http://127.0.0.1:${port}/golden`).then((r) => r.ok ? r.json() : null).catch(() => null);
  }
  if (!report) throw new Error(`worker did not start:\n${log.slice(-2000)}`);
  const one = await fetch(`http://127.0.0.1:${port}/plan`, { method: "POST",
    body: JSON.stringify({ workspace_id: "w", actor: "a", operation_id: "o", command: { kind: "claim_task", task_id: "t-1", expected_revision: 0 } }) }).then((r) => r.json());
  console.log(JSON.stringify({ runtime: report.runtime, cases: report.cases, failed: report.failed, single_plan_ok: one.ok, statements: one.plan?.statements.length }));
  const d1 = await fetch(`http://127.0.0.1:${port}/d1-parity`, { method: "POST" }).then((r) => r.json());
  console.log(JSON.stringify({ d1_steps: d1.steps, d1_mismatches: d1.mismatches?.length, batches: d1.batches, batch_mismatches: d1.batchMismatches, foreign_keys: d1.foreign_keys, error: d1.error }));
  for (const m of (d1.mismatches || []).slice(0, 5)) console.log(JSON.stringify(m).slice(0, 900));
  const host = await fetch(`http://127.0.0.1:${port}/host-checks`, { method: "POST" }).then((r) => r.json());
  console.log(JSON.stringify({ host_steps: host.steps, host_mismatches: host.mismatches?.length, concurrent_claims: host.concurrent, error: host.error }));
  for (const m of (host.mismatches || []).slice(0, 5)) console.log(JSON.stringify(m).slice(0, 900));
  const http = await httpChecks(`http://127.0.0.1:${port}`);
  console.log(JSON.stringify({ http_checks: http.length, http_failed: http.filter((r) => !r.ok).map((r) => r.name) }));
  for (const r of http.filter((x) => !x.ok)) console.log(JSON.stringify(r).slice(0, 700));
  code = http.length > 0 && http.every((r) => r.ok) && report.cases > 0 && report.failed.length === 0 && one.ok && d1.steps > 0 && d1.mismatches.length === 0 && d1.batchMismatches.length === 0
    && host.steps > 0 && host.mismatches.length === 0
    && host.concurrent?.applied === 1 && host.concurrent?.refused === 1 && host.concurrent?.assigned === 1 ? 0 : 1;
} catch (e) {
  console.error(e.message);
} finally {
  process.kill(-dev.pid, "SIGTERM");  // the wrangler process group this script started
  rmSync(persist, { recursive: true, force: true });
}
process.exit(code);
