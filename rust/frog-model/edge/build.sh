#!/bin/sh
# Build the frog:model planner as a WASI-free component and generate its JS glue and
# TypeScript bindings with jco. The core module is built for wasm32-unknown-unknown so
# the component imports only frog:model/{types,tracing}: no WASI shims are needed in a
# Worker. Output: generated/ (not committed; reproducible from the pinned toolchain).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
crate="$here/.."
cargo build --manifest-path "$crate/Cargo.toml" --release --lib --target wasm32-unknown-unknown --features component --offline
mkdir -p "$here/generated"
wasm-tools component new "$crate/target/wasm32-unknown-unknown/release/frog_model.wasm" -o "$here/generated/frog-model.component.wasm"
wasm-tools validate --features component-model "$here/generated/frog-model.component.wasm"
# --instantiation async: the host passes the compiled core module (a Worker imports it as
# a WebAssembly.Module) and the frog:model/tracing implementation explicitly.
npx --no-install jco transpile "$here/generated/frog-model.component.wasm" --name frog-model \
  --instantiation async --no-nodejs-compat --valid-lifting-optimization -o "$here/generated" --quiet
echo "generated: $(ls "$here/generated" | tr '\n' ' ')"
