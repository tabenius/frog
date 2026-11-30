// The frog:model planner through its generated component bindings (generated/, jco),
// speaking the same JSON as the native planner (`frog_model::plan`, `frog-model-plan`):
//   request  {workspace_id, actor, operation_id, command: {kind: "claim_task", ...}}
//   plan     {schema, read_only, result_kind, statements: [{sql, params}]}
//   error    the planner's message string (WIT 0.2.0 errors are untyped strings)
// JSON shape validation (unknown fields, wrong types) stays with the host, as for the
// native JSON entry point; this adapter maps names and values only.

// Commands whose WIT case carries one scalar instead of a record.
const SCALAR = { describe_task: "task_id", task_details: "task_id", verifications: "task_id", repositories: "limit" };
// Rust commands that WIT frog:model@0.2.0 does not expose (yet).
export const UNSUPPORTED = new Set(["take_over_task", "task_takeovers"]);

const camel = (s) => s.replace(/_([a-z])/g, (_, c) => c.toUpperCase());

function record(value) {
  const out = {};
  for (const [key, v] of Object.entries(value)) {
    if (v === null || v === undefined) continue;  // option<T>: absent
    out[camel(key)] = v && typeof v === "object" && !Array.isArray(v) ? record(v) : v;
  }
  return out;
}

export function toWit(request) {
  const { kind, ...fields } = request.command;
  if (UNSUPPORTED.has(kind)) throw new UnsupportedCommand(kind);
  const tag = kind.replace(/_/g, "-");
  const val = kind in SCALAR ? fields[SCALAR[kind]] : record(fields);
  return { workspaceId: request.workspace_id, actor: request.actor, operationId: request.operation_id, command: { tag, val } };
}

function parameter(p) {
  if (p.tag === "null") return null;
  if (p.tag === "text") return p.val;
  const n = Number(p.val);  // s64 arrives as BigInt; JSON plans carry numbers
  if (!Number.isSafeInteger(n)) throw new RangeError(`integer parameter ${p.val} exceeds the JSON-safe range`);
  return n;
}

export function fromWit(plan) {
  return {
    schema: plan.schema, read_only: plan.readOnly, result_kind: plan.resultKind,
    statements: plan.statements.map((s) => ({ sql: s.sql, params: s.params.map(parameter) })),
  };
}

export class UnsupportedCommand extends Error {
  constructor(kind) { super(`${kind} is not in WIT frog:model@0.2.0`); this.kind = kind; }
}

// instantiate: the generated `instantiate`; getCoreModule(path) → WebAssembly.Module.
export async function loadPlanner(instantiate, getCoreModule, { counter = () => {} } = {}) {
  // jco 1.42 declares versioned import names in the .d.ts but looks them up unversioned
  // in the JS; pass both so either generation works.
  const tracing = { counter }, types = {};
  const root = await instantiate(getCoreModule, {
    "frog:model/tracing@0.2.0": tracing, "frog:model/tracing": tracing,
    "frog:model/types@0.2.0": types, "frog:model/types": types,
  });
  return {
    plan(request) {
      try {
        return { ok: true, plan: fromWit(root.planner.planOperation(toWit(request))) };
      } catch (e) {
        if (root._util.isComponentError(e)) return { ok: false, error: e.payload };
        throw e;
      }
    },
  };
}
