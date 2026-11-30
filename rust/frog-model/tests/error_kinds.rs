#![cfg(feature = "sqlite")]
//! Execution errors are classified for reporting (`frog_model::error_kind`): the server
//! answers invalid → 400, refused → 409, storage → 503, always with the reason.
use frog_model::{Command, ErrorKind, Request};
use rusqlite::Connection;

fn database() -> Connection {
    let mut connection = Connection::open_in_memory().unwrap();
    connection.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
    connection.execute_batch(frog_model::MIGRATION).unwrap();
    connection.execute_batch(frog_model::SERVICE_MIGRATION).unwrap();
    frog_model::sqlite::upgrade_idea_schema(&mut connection, "frog_model_").unwrap();
    connection.execute_batch("INSERT INTO frog_model_workspaces VALUES('alpha','Alpha');").unwrap();
    connection
}

fn request(actor: &str, op: &str, command: Command) -> Request {
    Request { workspace_id: "alpha".into(), actor: actor.into(), operation_id: op.into(), command }
}

fn run(db: &mut Connection, actor: &str, op: &str, command: Command) -> Result<serde_json::Value, (ErrorKind, String)> {
    let req = request(actor, op, command);
    let claim = matches!(req.command, Command::ClaimTask { .. });
    let result = if claim { frog_model::sqlite::execute_exclusive_claim(db, req.clone(), "frog_model_") } else { frog_model::sqlite::execute(db, req.clone()) };
    result.map_err(|error| (frog_model::error_kind(&req, &error), error))
}

fn seed(db: &mut Connection) {
    run(db, "owner", "repo", Command::RegisterRepo { repo_id: "repo".into(), title: "Repo".into() }).unwrap();
    for (op, task) in [("t1", "one"), ("t2", "two")] {
        run(db, "owner", op, Command::CreateTask { repo_id: "repo".into(), task_id: task.into(), title: task.into(), priority: 1, initial_status: Some("todo".into()) }).unwrap();
    }
}

#[test]
fn a_claim_blocked_by_unparked_work_is_a_refusal_with_its_reason() {
    let mut db = database();
    seed(&mut db);
    run(&mut db, "local-client", "claim-one", Command::ClaimTask { task_id: "one".into(), expected_revision: 0 }).unwrap();
    let (kind, reason) = run(&mut db, "local-client", "claim-two", Command::ClaimTask { task_id: "two".into(), expected_revision: 0 }).unwrap_err();
    assert_eq!((kind, kind.code()), (ErrorKind::Refused, "refused"));
    assert_eq!(reason, "explicit pause or handoff of current work is required");
}

#[test]
fn planner_validation_is_invalid() {
    let mut db = database();
    let (kind, reason) = run(&mut db, "owner", "bad", Command::ClaimTask { task_id: "has space".into(), expected_revision: 0 }).unwrap_err();
    assert_eq!(kind, ErrorKind::Invalid);
    assert_eq!(reason, "IDs must be 1-120 ASCII identifier characters");
}

#[test]
fn an_unsupported_data_format_is_its_own_kind() {
    let error = frog_model::data_format::require_current("20200101-1").unwrap_err();
    let kind = frog_model::error_kind(&request("a", "o", Command::Repositories { limit: 1 }), &error);
    assert_eq!((kind, kind.code()), (ErrorKind::UnsupportedFormat, "unsupported-format"));
}

#[test]
fn a_dependency_cycle_is_a_refusal_whatever_the_adapter() {
    assert_eq!(frog_model::error_kind(&request("a", "o", Command::AddDependency { task_id: "a".into(), depends_on: "b".into() }), "dependency would create a cycle"), ErrorKind::Refused);
}

#[test]
fn a_broken_store_is_a_storage_failure_with_sqlite_detail() {
    let mut db = database();
    seed(&mut db);
    db.execute_batch("PRAGMA foreign_keys=OFF; DROP TABLE frog_model_events; PRAGMA foreign_keys=ON;").unwrap();
    let (kind, reason) = run(&mut db, "owner", "rename", Command::EditTask { task_id: "one".into(), expected_revision: 0, title: Some("Renamed".into()), priority: None }).unwrap_err();
    assert_eq!(kind, ErrorKind::Storage);
    assert!(reason.contains("frog_model_events"), "{reason}");
}
