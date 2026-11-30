# frog-model edge bindings

Generated TypeScript bindings for the `frog:model@0.3.0` planner (`../wit/model.wit`),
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

Not covered yet: the native adapter's checks outside the plan (schema version, the
exclusive claim against unparked work, the completion fence); a D1 host offering claims or
finishes must add them. Trusted execution context (actor/workspace from the host) is also
still open.
