//! D1 batch mapping must be executable against the same schema and produce the
//! same state as the native SQLite adapter. This is a parity bridge test, not a
//! claim that Workers natively runs the component model.
use frog_model::{d1, Command, Request};
use rusqlite::{params_from_iter, types::Value as SqlValue, Connection};
use serde_json::Value;

fn database() -> Connection {
    let connection = Connection::open_in_memory().unwrap();
    connection
        .execute_batch("PRAGMA foreign_keys=ON;")
        .unwrap();
    connection.execute_batch(frog_model::MIGRATION).unwrap();
    connection
        .execute_batch(frog_model::SERVICE_MIGRATION)
        .unwrap();
    let mut connection = connection;
    frog_model::sqlite::upgrade_idea_schema(&mut connection, "frog_model_").unwrap();
    connection
        .execute_batch("INSERT INTO frog_model_workspaces VALUES('alpha','Alpha');")
        .unwrap();
    connection
}

fn request(command: Command) -> Request {
    Request {
        workspace_id: "alpha".into(),
        actor: "owner".into(),
        operation_id: "register-frog".into(),
        command,
    }
}

fn sql_value(value: &Value) -> SqlValue {
    match value {
        Value::Null => SqlValue::Null,
        Value::String(text) => SqlValue::Text(text.clone()),
        Value::Number(number) => SqlValue::Integer(number.as_i64().unwrap()),
        other => panic!("D1 mapper must refuse {other}"),
    }
}

fn apply_d1_batch(connection: &mut Connection, batch: &Value) {
    let transaction = connection.transaction().unwrap();
    for statement in batch["statements"].as_array().unwrap() {
        let params = statement["params"]
            .as_array()
            .unwrap()
            .iter()
            .map(sql_value)
            .collect::<Vec<_>>();
        let sql = statement["sql"].as_str().unwrap();
        let mut prepared = transaction.prepare(sql).unwrap();
        if sql.trim_start().to_ascii_uppercase().starts_with("SELECT") {
            // The D1 host collects these rows; this parity test only needs the
            // statement to execute against the same schema.
            let _ = prepared.query(params_from_iter(params)).unwrap();
        } else {
            prepared.execute(params_from_iter(params)).unwrap();
        }
    }
    transaction.commit().unwrap();
}

fn repositories(connection: &Connection) -> Vec<(String, String)> {
    connection
        .prepare("SELECT repo_id,title FROM frog_model_repos WHERE workspace_id='alpha' ORDER BY repo_id")
        .unwrap()
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap()
}

#[test]
fn mapped_batch_matches_native_registration() {
    let request = request(Command::RegisterRepo {
        repo_id: "frog".into(),
        title: "Frog".into(),
    });

    let mut native = database();
    let native_result = frog_model::sqlite::execute(&mut native, request.clone()).unwrap();
    assert_eq!(native_result["items"][0]["status"], "applied");

    let batch = d1::map_request(request).unwrap().to_value();
    let mut edge = database();
    apply_d1_batch(&mut edge, &batch);

    assert_eq!(repositories(&native), repositories(&edge));
    assert_eq!(
        repositories(&edge),
        vec![("frog".to_string(), "Frog".to_string())]
    );
}

#[test]
fn mapped_read_only_plan_is_executable_in_one_batch() {
    let batch = d1::map_request(request(Command::Repositories { limit: 20 }))
        .unwrap()
        .to_value();
    assert_eq!(batch["schema"], d1::BATCH_SCHEMA);
    assert_eq!(batch["read_only"], true);
    let mut edge = database();
    apply_d1_batch(&mut edge, &batch);
    assert!(repositories(&edge).is_empty());
}
