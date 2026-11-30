// Starts the proof Worker under local workerd (wrangler dev) and requires every golden
// case to match the native planner there too. Run `npm run build` first.
import { spawn } from "node:child_process";
import { setTimeout as sleep } from "node:timers/promises";

const port = 18788;
const dev = spawn("npx", ["--no-install", "wrangler", "dev", "--config", "worker/wrangler.jsonc", "--ip", "127.0.0.1", "--port", String(port),
  "--show-interactive-dev-session=false"], { cwd: new URL("..", import.meta.url), env: { ...process.env, WRANGLER_SEND_METRICS: "false", CI: "1" }, detached: true });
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
  code = report.cases > 0 && report.failed.length === 0 && one.ok ? 0 : 1;
} catch (e) {
  console.error(e.message);
} finally {
  process.kill(-dev.pid, "SIGTERM");  // the wrangler process group this script started
}
process.exit(code);
