//! Cloudflare D1 batch mapping for trusted Frog model plans.
//!
//! The planner remains the only place that decides *what* to execute. This
//! adapter only translates an already-approved [`Plan`] into the JSON shape a
//! D1 host binds with `db.batch()`. It refuses shapes that the D1 binding
//! cannot represent faithfully, rather than coercing them and producing a
//! different result from the native SQLite adapter.
//!
//! Atomicity is the host's responsibility: a D1 batch must be executed as one
//! `db.batch()` call inside the Worker request. Splitting these statements
//! across requests would break the same transaction guarantee the native
//! adapter gets from its write transaction.
use serde::Serialize;
use serde_json::{json, Value};

/// Wire shape emitted for the host's `db.batch()` glue.
pub const BATCH_SCHEMA: &str = "frog.model-d1-batch.v1";
/// Keep a hostile or accidental plan from producing an unbounded Worker batch.
pub const MAX_STATEMENTS: usize = 128;
pub const MAX_SQL_BYTES: usize = 16 * 1024;
pub const MAX_PARAM_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct D1Statement {
    pub sql: String,
    pub params: Vec<Value>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct D1Batch {
    pub schema: &'static str,
    pub plan_schema: String,
    pub result_kind: String,
    pub read_only: bool,
    pub statements: Vec<D1Statement>,
}

impl D1Batch {
    /// JSON accepted by the transition bridge. The Worker still needs to call
    /// `db.batch(batch.statements)` and keep the envelope fields for telemetry.
    pub fn to_value(&self) -> Value {
        json!({
            "schema": self.schema,
            "plan_schema": self.plan_schema,
            "result_kind": self.result_kind,
            "read_only": self.read_only,
            "statements": self.statements,
        })
    }
}

/// Validate and translate one planner output. No SQL is parsed here beyond the
/// single-statement guard; the SQL text is trusted because the planner owns it.
pub fn map_plan(plan: &crate::Plan) -> Result<D1Batch, String> {
    if plan.schema != crate::CONTRACT {
        return Err(format!("unsupported plan schema {}", plan.schema));
    }
    if plan.statements.len() > MAX_STATEMENTS {
        return Err(format!(
            "D1 batch exceeds {MAX_STATEMENTS} statements: {}",
            plan.statements.len()
        ));
    }
    let statements = plan
        .statements
        .iter()
        .enumerate()
        .map(|(index, statement)| map_statement(index, statement))
        .collect::<Result<Vec<_>, _>>()?;
    Ok(D1Batch {
        schema: BATCH_SCHEMA,
        plan_schema: plan.schema.clone(),
        result_kind: plan.result_kind.clone(),
        read_only: plan.read_only,
        statements,
    })
}

/// Convenience for hosts that plan from a request directly.
pub fn map_request(request: crate::Request) -> Result<D1Batch, String> {
    map_plan(&crate::plan(request)?)
}

fn map_statement(index: usize, statement: &crate::Statement) -> Result<D1Statement, String> {
    let sql = statement.sql.trim();
    if sql.is_empty() {
        return Err(format!("statement {index} is empty"));
    }
    if sql.len() > MAX_SQL_BYTES {
        return Err(format!("statement {index} SQL exceeds {MAX_SQL_BYTES} bytes"));
    }
    // D1 prepares one statement at a time. A semicolon inside a planned
    // statement would either be refused at runtime or execute more than the
    // planner authorized, so fail closed here.
    if sql.contains(';') {
        return Err(format!("statement {index} is not a single D1 statement"));
    }
    let params = statement
        .params
        .iter()
        .map(|value| map_parameter(index, value))
        .collect::<Result<Vec<_>, _>>()?;
    Ok(D1Statement {
        sql: sql.into(),
        params,
    })
}

fn map_parameter(index: usize, value: &Value) -> Result<Value, String> {
    match value {
        Value::Null => Ok(Value::Null),
        Value::String(text) => {
            if text.len() > MAX_PARAM_BYTES {
                return Err(format!("statement {index} has an oversized string parameter"));
            }
            Ok(Value::String(text.clone()))
        }
        Value::Number(number) => match number.as_i64() {
            Some(integer) => Ok(json!(integer)),
            None => Err(format!("statement {index} has a non-integer D1 parameter")),
        },
        // The component bridge also maps only null/text/integer. Arrays would
        // require a second binding convention and objects have no D1 analogue.
        _ => Err(format!("statement {index} has an unsupported D1 parameter type")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Command, Request};
    use serde_json::json;

    fn request(command: Command) -> Request {
        Request {
            workspace_id: "alpha".into(),
            actor: "owner".into(),
            operation_id: "op".into(),
            command,
        }
    }

    #[test]
    fn repository_registration_maps_to_one_d1_statement() {
        let batch = map_request(request(Command::RegisterRepo {
            repo_id: "frog".into(),
            title: "Frog".into(),
        }))
        .unwrap();
        assert_eq!(batch.schema, BATCH_SCHEMA);
        assert_eq!(batch.plan_schema, crate::CONTRACT);
        assert_eq!(batch.result_kind, "mutation");
        assert!(!batch.read_only);
        assert!(batch.statements.len() > 1);
        let value = batch.to_value();
        let entity = value["statements"]
            .as_array()
            .unwrap()
            .iter()
            .find(|statement| {
                statement["sql"]
                    .as_str()
                    .unwrap()
                    .contains("INSERT INTO frog_model_repos")
            })
            .unwrap();
        assert_eq!(entity["params"][4], json!("frog"));
        assert_eq!(entity["params"][6], json!("Frog"));
    }

    #[test]
    fn read_only_plans_keep_their_contract_metadata() {
        let batch = map_request(request(Command::Repositories { limit: 20 })).unwrap();
        assert!(batch.read_only);
        assert_eq!(batch.result_kind, "repositories");
        assert_eq!(batch.to_value()["statements"][0]["params"][1], json!(20));
    }

    #[test]
    fn foreign_plan_schemas_are_refused() {
        let mut plan = crate::plan(request(Command::Repositories { limit: 20 })).unwrap();
        plan.schema = "other.contract".into();
        assert!(map_plan(&plan).is_err());
    }

    #[test]
    fn multiple_or_empty_statements_are_refused() {
        let mut plan = crate::plan(request(Command::Repositories { limit: 20 })).unwrap();
        plan.statements[0].sql.push(';');
        assert!(map_plan(&plan).is_err());
        plan.statements[0].sql = "  ".into();
        assert!(map_plan(&plan).is_err());
    }

    #[test]
    fn unsupported_parameters_are_refused_without_coercion() {
        let mut plan = crate::plan(request(Command::Repositories { limit: 20 })).unwrap();
        plan.statements[0].params.push(json!({"actor": "owner"}));
        assert!(map_plan(&plan).is_err());
        plan.statements[0].params.pop();
        plan.statements[0].params.push(json!([1, 2]));
        assert!(map_plan(&plan).is_err());
        plan.statements[0].params.pop();
        plan.statements[0].params.push(json!(1.5));
        assert!(map_plan(&plan).is_err());
    }

    #[test]
    fn oversized_batches_are_refused() {
        let mut plan = crate::plan(request(Command::Repositories { limit: 20 })).unwrap();
        plan.statements = vec![plan.statements[0].clone(); MAX_STATEMENTS + 1];
        assert!(map_plan(&plan).is_err());
    }
}
