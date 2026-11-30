// Starts the proof Worker under local workerd (wrangler dev) and requires every golden
// case to match the native planner there too. Run `npm run build` first.
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const port = 18788;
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
  code = report.cases > 0 && report.failed.length === 0 && one.ok && d1.steps > 0 && d1.mismatches.length === 0 && d1.batchMismatches.length === 0
    && host.steps > 0 && host.mismatches.length === 0
    && host.concurrent?.applied === 1 && host.concurrent?.refused === 1 && host.concurrent?.assigned === 1 ? 0 : 1;
} catch (e) {
  console.error(e.message);
} finally {
  process.kill(-dev.pid, "SIGTERM");  // the wrangler process group this script started
  rmSync(persist, { recursive: true, force: true });
}
process.exit(code);
