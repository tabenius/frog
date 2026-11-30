// Executing frog:model plans in Cloudflare D1, as the native SQLite adapter does.
//
//   mapPlan(plan)        the JS counterpart of Rust `d1::map_plan`: validate a planner
//                        plan and produce the `frog.model-d1-batch.v1` envelope (same
//                        limits, same refusals, sizes in UTF-8 bytes like Rust).
//   execute(db, batch)   run the whole batch with ONE `db.batch()` (D1 runs it as one
//                        transaction) and shape the result like `sqlite::execute`:
//                        {schema: "frog.model-result.v1", kind, items: rows of the last
//                        statement}, with the JSON-list columns decoded.
//
// Not here (the native adapter does it outside the plan): the schema-version check, the
// exclusive-claim check for unparked work, and the completion fence. A D1 host that
// offers claims or finishes must add those before adopting this.

export const BATCH_SCHEMA = "frog.model-d1-batch.v1";
export const PLAN_SCHEMA = "frog.model.v1";
export const MAX_STATEMENTS = 128;
export const MAX_SQL_BYTES = 16 * 1024;
export const MAX_PARAM_BYTES = 64 * 1024;
const JSON_LIST_COLUMNS = new Set(["unmet_dependencies", "dependencies", "blocks", "conflicts", "conflicts_in_progress"]);
const bytes = (text) => new TextEncoder().encode(text).length;

export class D1MappingError extends Error {}

function mapParameter(index, value) {
  if (value === null) return null;
  if (typeof value === "string") {
    if (bytes(value) > MAX_PARAM_BYTES) throw new D1MappingError(`statement ${index} has an oversized string parameter`);
    return value;
  }
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new D1MappingError(`statement ${index} has a non-integer D1 parameter`);
    return value;
  }
  throw new D1MappingError(`statement ${index} has an unsupported D1 parameter type`);
}

export function mapPlan(plan) {
  if (plan.schema !== PLAN_SCHEMA) throw new D1MappingError(`unsupported plan schema ${plan.schema}`);
  if (plan.statements.length > MAX_STATEMENTS) {
    throw new D1MappingError(`D1 batch exceeds ${MAX_STATEMENTS} statements: ${plan.statements.length}`);
  }
  const statements = plan.statements.map((statement, index) => {
    const sql = statement.sql.trim();
    if (!sql) throw new D1MappingError(`statement ${index} is empty`);
    if (bytes(sql) > MAX_SQL_BYTES) throw new D1MappingError(`statement ${index} SQL exceeds ${MAX_SQL_BYTES} bytes`);
    // D1 prepares one statement at a time; a semicolon would run more than was planned.
    if (sql.includes(";")) throw new D1MappingError(`statement ${index} is not a single D1 statement`);
    return { sql, params: statement.params.map((value) => mapParameter(index, value)) };
  });
  return { schema: BATCH_SCHEMA, plan_schema: plan.schema, result_kind: plan.result_kind, read_only: plan.read_only, statements };
}

export function decodeRow(row) {
  const out = {};
  for (const [name, value] of Object.entries(row)) {
    out[name] = typeof value === "string" && JSON_LIST_COLUMNS.has(name) ? JSON.parse(value) : value;
  }
  return out;
}

export async function execute(db, batch) {
  if (batch.schema !== BATCH_SCHEMA) throw new D1MappingError(`unsupported batch schema ${batch.schema}`);
  const results = await db.batch(batch.statements.map((s) => db.prepare(s.sql).bind(...s.params)));
  const last = results.at(-1);
  return { schema: "frog.model-result.v1", kind: batch.result_kind, items: (last?.results ?? []).map(decodeRow) };
}
