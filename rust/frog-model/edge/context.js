// Trusted execution context for an edge host, mirroring the native model server
// (rust/frog-model/src/bin/server.rs `operation_request`, `read_request`).
//
// Who acts, in which workspace, comes from the host: its authentication yields a
// principal {actor, workspaces: {id: "read" | "write"}}; the workspace is the URL's. The
// request body supplies only `operation_id` and `command`; identity fields in it are
// ignored, exactly as natively. The clock is the database's: no command carries time.
//
// Commands are validated strictly before planning, with serde's messages: the generated
// component bindings would silently drop unknown fields, where native Rust refuses them.
// contracts/trusted-context.v1.json (native) is the reference.

// Rust `Command` variants in declaration order (serde lists them in this order), each
// with its fields in declaration order: [name, type]. Types: str, u8, u32, bool,
// fields (TaskEditFields); a trailing "?" marks Option (missing or null → None).
export const COMMANDS = {
  register_repo: [["repo_id", "str"], ["title", "str"]],
  create_task: [["repo_id", "str"], ["task_id", "str"], ["title", "str"], ["priority", "u8"], ["initial_status", "str?"]],
  add_dependency: [["task_id", "str"], ["depends_on", "str"]],
  remove_dependency: [["task_id", "str"], ["depends_on", "str"]],
  add_conflict: [["task_id", "str"], ["conflicts_with", "str"], ["reason", "str?"]],
  remove_conflict: [["task_id", "str"], ["conflicts_with", "str"]],
  claim_task: [["task_id", "str"], ["expected_revision", "u32"]],
  take_over_task: [["task_id", "str"], ["expected_revision", "u32"], ["expected_assignee", "str?"], ["lease_id", "str"], ["reason", "str"]],
  task_takeovers: [["task_id", "str"], ["limit", "u32"], ["after", "str?"]],
  task_history: [["task_id", "str"], ["limit", "u32"], ["after", "str?"]],
  transition_task: [["task_id", "str"], ["expected_revision", "u32"], ["status", "str"]],
  cancel_task: [["task_id", "str"], ["expected_revision", "u32"]],
  edit_task: [["task_id", "str"], ["expected_revision", "u32"], ["title", "str?"], ["priority", "u8?"]],
  edit_task_fields: [["task_id", "str"], ["expected_revision", "u32"], ["fields", "fields"]],
  task_details: [["task_id", "str"]],
  provider_import: [["source", "str"], ["external_id", "str"], ["repo_id", "str"], ["task_id", "str"], ["title", "str"], ["priority", "u8"],
    ["status", "str"], ["expected_revision", "u32?"], ["why", "str?"], ["what_text", "str?"]],
  provider_outbox: [["source", "str"], ["limit", "u32"], ["after", "str?"]],
  record_verification: [["task_id", "str"], ["expected_revision", "u32"], ["target", "str"], ["passed", "bool"]],
  verifications: [["task_id", "str"]],
  acquire_lock: [["scope", "str"], ["lease_id", "str"], ["ttl_seconds", "u32"]],
  release_lock: [["scope", "str"], ["lease_id", "str"]],
  locks: [["limit", "u32"], ["after", "str?"]],
  describe_task: [["task_id", "str"]],
  board: [["repo_id", "str?"], ["limit", "u32"], ["after", "str?"]],
  repositories: [["limit", "u32"]],
  events: [["after", "str"], ["limit", "u32"]],
};
export const TASK_EDIT_FIELDS = [["title", "str?"], ["priority", "u8?"], ["repo_id", "str?"], ["why", "str?"], ["what_text", "str?"], ["roi_note", "str?"]];
// Serialized only when set (Rust `skip_serializing_if = "Option::is_none"`).
const SKIP_NONE = new Set(["create_task.initial_status"]);

export class ContextError extends Error {
  constructor(message, status = 400, code = "invalid") { super(message); this.status = status; this.code = code; }
}

// serde's description of an unexpected JSON value.
function unexpected(v) {
  if (v === null) return "null";
  if (typeof v === "boolean") return `boolean \`${v}\``;
  if (typeof v === "number") return Number.isInteger(v) ? `integer \`${v}\`` : `floating point \`${v}\``;
  if (typeof v === "string") return `string ${JSON.stringify(v)}`;
  if (Array.isArray(v)) return "sequence";
  return "map";
}
const quoteList = (names) => names.length === 1 ? `\`${names[0]}\`` : names.length === 2 ? `\`${names[0]}\` or \`${names[1]}\`` : `one of ${names.map((n) => `\`${n}\``).join(", ")}`;

function checkValue(type, v) {
  const optional = type.endsWith("?");
  const base = optional ? type.slice(0, -1) : type;
  if (optional && v === null) return null;
  if (base === "str") {
    if (typeof v !== "string") throw new ContextError(`invalid type: ${unexpected(v)}, expected a string`);
    return v;
  }
  if (base === "bool") {
    if (typeof v !== "boolean") throw new ContextError(`invalid type: ${unexpected(v)}, expected a boolean`);
    return v;
  }
  if (base === "u8" || base === "u32") {
    if (typeof v !== "number" || !Number.isInteger(v)) throw new ContextError(`invalid type: ${unexpected(v)}, expected ${base}`);
    if (v < 0 || v > (base === "u8" ? 255 : 4294967295)) throw new ContextError(`invalid value: integer \`${v}\`, expected ${base}`);
    return v;
  }
  if (base === "fields") {
    if (!v || typeof v !== "object" || Array.isArray(v)) throw new ContextError(`invalid type: ${unexpected(v)}, expected struct TaskEditFields`);
    return struct(TASK_EDIT_FIELDS, v, "");
  }
  throw new Error(`unknown field type ${type}`);
}

// Deserialize like serde derive with deny_unknown_fields: keys visited in sorted order
// (serde_json maps are BTreeMaps), then the first missing required field in declaration order.
function struct(fields, value, kind) {
  const types = new Map(fields);
  const out = {};
  for (const key of Object.keys(value).sort()) {
    if (key === "kind" && kind) continue;
    if (!types.has(key)) throw new ContextError(`unknown field \`${key}\`, expected ${quoteList(fields.map(([n]) => n))}`);
    out[key] = checkValue(types.get(key), value[key]);
  }
  for (const [name, type] of fields) {
    if (name in out) continue;
    if (!type.endsWith("?")) throw new ContextError(`missing field \`${name}\``);
    out[name] = null;
  }
  // Rust field order; Option::None serialized as null except where Rust skips it.
  const ordered = kind ? { kind } : {};
  for (const [name] of fields) if (!(out[name] === null && SKIP_NONE.has(`${kind}.${name}`))) ordered[name] = out[name];
  return ordered;
}

export function parseCommand(command) {
  if (Array.isArray(command)) {
    const first = command[0];
    if (typeof first !== "string") throw new ContextError(`invalid type: ${unexpected(first)}, expected variant identifier`);
    throw new ContextError("commands must be JSON objects");
  }
  if (!command || typeof command !== "object") throw new ContextError(`invalid type: ${unexpected(command)}, expected internally tagged enum Command`);
  if (!("kind" in command)) throw new ContextError("missing field `kind`");
  const kind = command.kind;
  if (typeof kind !== "string") throw new ContextError(`invalid type: ${unexpected(kind)}, expected variant identifier`);
  if (!(kind in COMMANDS)) throw new ContextError(`unknown variant \`${kind}\`, expected ${quoteList(Object.keys(COMMANDS))}`);
  return struct(COMMANDS[kind], command, kind);
}

/**
 * POST /v1/workspaces/{workspace}/operations: a planner request whose identity comes from
 * the authenticated principal; the body supplies only operation_id and command.
 * principal: {actor, workspaces: {[id]: "read" | "write"}}; options.allowTakeover.
 */
export function trustedRequest(principal, workspace, body, { allowTakeover = false } = {}) {
  const role = principal?.workspaces?.[workspace];
  if (!role) throw new ContextError("unknown workspace for this principal", 404, "not_found");
  if (role !== "write") throw new ContextError("this workspace role may not write", 403, "forbidden");
  const command = body?.command;
  // Native policy, checked before parsing (server.rs operation_request), same messages.
  if (command?.kind === "transition_task" && command?.status === "done") throw new ContextError("completion requires the fenced finish endpoint");
  if (command?.kind === "record_verification") throw new ContextError("verification receipts may only be written by the server runner");
  if (command?.kind === "take_over_task" && !allowTakeover) throw new ContextError("administrative takeover is disabled on this host");
  const parsed = parseCommand(command ?? null);
  const operationId = body?.operation_id ?? null;
  if (typeof operationId !== "string") throw new ContextError(`invalid type: ${unexpected(operationId)}, expected a string`);
  return { workspace_id: workspace, actor: principal.actor, operation_id: operationId, command: parsed };
}

/** GET /v1/workspaces/{workspace}/{resource}?query: the read routes, operation "read". */
export function readRequest(principal, workspace, resource, query) {
  if (!principal?.workspaces?.[workspace]) throw new ContextError("unknown workspace or view for this principal", 404, "not_found");
  const get = (k) => (query[k] === undefined ? null : query[k]);
  let limit = 200;
  if (query.limit !== undefined) {
    if (!/^\+?\d+$/.test(query.limit) || Number(query.limit) > 4294967295) throw new ContextError("invalid limit");
    limit = Number(query.limit);
  }
  const commands = {
    board: () => ({ kind: "board", repo_id: get("repo"), limit, after: get("after") }),
    repositories: () => ({ kind: "repositories", limit }),
    events: () => ({ kind: "events", after: get("after") ?? "0", limit }),
    tasks: () => get("task") === null ? null : { kind: "describe_task", task_id: get("task") },
    "task-details": () => get("task") === null ? null : { kind: "task_details", task_id: get("task") },
    "task-takeovers": () => get("task") === null ? null : { kind: "task_takeovers", task_id: get("task"), limit, after: get("after") },
    "task-history": () => get("task") === null ? null : { kind: "task_history", task_id: get("task"), limit, after: get("after") },
    "provider-outbox": () => get("source") === null ? null : { kind: "provider_outbox", source: get("source"), limit, after: get("after") },
    verifications: () => get("task") === null ? null : { kind: "verifications", task_id: get("task") },
    locks: () => ({ kind: "locks", limit, after: get("after") }),
  };
  const command = commands[resource]?.();
  if (!command) throw new ContextError("unsupported resource");
  return { workspace_id: workspace, actor: principal.actor, operation_id: "read", command: parseCommand(command) };
}
