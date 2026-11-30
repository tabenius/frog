# frog-model edge bindings

Generated TypeScript bindings for the `frog:model@0.3.0` planner (`../wit/model.wit`),
for an edge host such as a Cloudflare Worker, checked against the native planner.

```sh
npm ci
npm run build         # cargo (wasm32-unknown-unknown) → wasm-tools component new → jco transpile → generated/
npm test              # every golden case through the generated bindings in Node
npm run worker:test   # the same in workerd (local `wrangler dev`, never deployed)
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

Not covered yet: executing the plans in D1 from the Worker (the Rust `d1::map_plan`
envelope has no JS counterpart) and trusted execution context.
