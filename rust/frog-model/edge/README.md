# frog-model edge bindings

Generated TypeScript bindings for the `frog:model@0.4.0` planner (`../wit/model.wit`),
for an edge host such as a Cloudflare Worker, checked against the native planner.

```sh
npm ci
npm run build         # cargo (wasm32-unknown-unknown) → wasm-tools component new → jco transpile → generated/
npm test              # every golden case through the generated bindings in Node
npm run worker:test   # the same in workerd, plus the D1 replay (local `wrangler dev`, fresh local D1, never deployed)
```

- **WASI-free component.** The core module is built for `wasm32-unknown-unknown`, so the
  component imports only `frog:model/types` and `frog:model/tracing`. The `wasm32-wasip2`
  build pulls in about 15 WASI interfaces from std, which a Worker would have to shim.
- **Generated, not committed.** `generated/` (JS glue, `.d.ts` bindings, core modules) is
  rebuilt from the pinned toolchain: jco 1.42.0, wasm-tools, the crate's Rust.
- **`planner.js`** maps the native JSON request/plan shape (`frog_model::plan`,
  `frog-model-plan`) to the generated WIT shape and back. `s64` parameters arrive as
  BigInt and must be JSON-safe integers; JSON shape validation stays with the host.
  Errors are typed (WIT `model-error`) and come back as `{kind, message}` with kind
  `invalid`, `refused`, `storage` or `unsupported-format`.
- **Golden contract.** `../../../contracts/planner-golden.v2.json` (from
  `scripts/planner_golden.py --update`): every WIT command plus refusals, with the native
  plan or typed error. `tests/planner_golden.rs` keeps the native planner on it; `npm test` and
  `npm run worker:test` require the generated bindings to match it exactly.
- **`worker/`** is the proof Worker: core modules imported as compiled `WebAssembly.Module`s
  (`CompiledWasm` rule), `POST /plan`, `GET /golden`.

- **`d1.js`** executes plans in Cloudflare D1: `mapPlan` is the JS counterpart of Rust
  `d1::map_plan` (same envelope, limits and refusals; sizes in UTF-8 bytes), `execute` runs
  the batch with one `db.batch()` (one D1 transaction) and shapes the result like the
  native adapter (`frog.model-result.v1`, JSON-list columns decoded).
- **D1 parity.** `../../../contracts/d1-parity.v1.json` (from `tests/d1_parity.rs`) holds the
  model schema, a 30-step scenario with native results (applied mutations, revision and
  ownership conflicts, a takeover, reads, the event log; database-clock `*_at` fields
  normalized) and Rust's batch for every golden plan. `npm run worker:test` replays it in a
  fresh local D1 through the generated planner; every step and batch must match.

- **`host.js`** `executeChecked(db, request, plan, {mode, fence})` adds the native adapter's
  checks outside the plan, atomically: foreign keys and schema version (an `idea` needs v2)
  always; for `mode: "claim"` no other unparked work of the actor; for `mode: "finish"` runner
  evidence, the exact live lease and a fresh verification, then the lease is released if the
  finish applied. Each check is a guard statement at the head of the same `db.batch()` that
  raises an SQL error when it fails (rolling the batch back); a read-only diagnosis returns
  the native refusal (`{kind, message}`, e.g. `refused` / `explicit pause or handoff of
  current work is required`). `execute` in `d1.js` stays the unchecked primitive.
- **Host-check parity.** `host_checks` in `d1-parity.v1.json` (native
  `execute_exclusive_claim`, `execute_verified_finish`, `execute`) is replayed by
  `npm run worker:test` on its own fresh D1: every refusal, the successful finish releasing
  its lease, schema versions 3 and 1. Plus a concurrency probe: one actor claiming two tasks
  at once gets exactly one.

- **`context.js`** is the trusted execution context. `trustedRequest(principal, workspace,
  body)` builds the planner request the way the native server does (`operation_request`):
  actor from the host's authenticated principal, workspace from the URL, only
  `operation_id` and `command` from the body (identity fields there are ignored); the native
  policy refusals (completion only via the fenced finish, receipts only from the runner,
  takeover only when the host allows it); per-workspace roles (`read` / `write`). Commands are
  validated strictly with serde's own messages (keys in sorted order, like serde_json), since
  the generated bindings would silently drop unknown fields. `readRequest` mirrors the read
  routes (including `task-history`). The clock is the database's: no command carries time.
- **`server.js`** `createModelHandler({db, planner, authenticate})`: the native HTTP API
  (`/health`, `POST /v1/workspaces/{ws}/operations`, the read routes, `work-policy`) with
  native statuses and `{error, code, reason}`; claims use the exclusive-claim check; the
  runner-only routes (`verify`, `finish`, `work-handoff`) answer 501.
- **Trusted-context contract.** `../../../contracts/trusted-context.v1.json` is generated from
  the native server's `operation_request` / `read_request` (test `trusted_context_contract`);
  `npm test` requires the edge to reproduce every request and message, and checks the command
  table against `wit/model.wit`. `npm run worker:test` drives the HTTP API in workerd: 401s,
  roles, an actor in the body ignored, the exclusive claim, every policy refusal, idempotency
  and revision conflicts.

The local proof Worker authenticates with fixed test tokens; a real host supplies
`authenticate` (e.g. from Cloudflare Access) and its own principal-to-workspace roles.
