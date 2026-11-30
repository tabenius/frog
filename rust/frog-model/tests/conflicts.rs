#![cfg(feature = "sqlite")]
//! Task conflicts: symmetric, stored once in order, idempotent; a claim is refused and
//! the board shows the task blocked while a conflicting task is in progress.
use rusqlite::Connection;
use serde_json::{json, Value};

fn database() -> Connection {
    let mut db = Connection::open_in_memory().unwrap();
    db.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
    db.execute_batch(frog_model::MIGRATION).unwrap();
    db.execute_batch(frog_model::SERVICE_MIGRATION).unwrap();
    frog_model::sqlite::upgrade_idea_schema(&mut db, "frog_model_").unwrap();
    db.execute_batch("INSERT INTO frog_model_workspaces VALUES('w','W')").unwrap();
    db
}

fn run(db: &mut Connection, actor: &str, op: &str, command: Value) -> Value {
    let request = serde_json::from_value(json!({"workspace_id":"w","actor":actor,"operation_id":op,"command":command})).unwrap();
    frog_model::sqlite::execute(db, request).unwrap()
}
fn status(result: &Value) -> &str { result["items"][0]["status"].as_str().unwrap() }
fn board(db: &mut Connection) -> Vec<Value> { run(db, "r", "read", json!({"kind":"board","repo_id":null,"limit":50,"after":null}))["items"].as_array().unwrap().clone() }

#[test]
fn conflicts_gate_claims_and_show_on_the_board() {
    let mut db = database();
    run(&mut db, "a", "repo", json!({"kind":"register_repo","repo_id":"repo","title":"Repo"}));
    for t in ["x", "y"] { run(&mut db, "a", &format!("c-{t}"), json!({"kind":"create_task","repo_id":"repo","task_id":t,"title":t,"priority":1,"initial_status":"todo"})); }
    assert_eq!(status(&run(&mut db, "a", "k1", json!({"kind":"add_conflict","task_id":"y","conflicts_with":"x","reason":"same files"}))), "applied");
    assert_eq!(status(&run(&mut db, "a", "k2", json!({"kind":"add_conflict","task_id":"x","conflicts_with":"y","reason":null}))), "applied");
    let rows: Vec<(String, String, Option<String>)> = db.prepare("SELECT task_id,conflicts_with,reason FROM frog_model_conflicts").unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?))).unwrap().map(Result::unwrap).collect();
    assert_eq!(rows, vec![("x".into(), "y".into(), Some("same files".into()))], "one row, in order, first reason kept");
    assert_eq!(status(&run(&mut db, "alice", "claim-x", json!({"kind":"claim_task","task_id":"x","expected_revision":0}))), "applied");
    let b = board(&mut db);
    let y = b.iter().find(|r| r["id"] == "y").unwrap();
    assert_eq!((y["lane"].as_str(), &y["conflicts"], &y["conflicts_in_progress"]), (Some("blocked"), &json!(["x"]), &json!(["x"])));
    assert_eq!(status(&run(&mut db, "bob", "claim-y", json!({"kind":"claim_task","task_id":"y","expected_revision":0}))), "conflict");
    // When the conflicting task is no longer in progress, y can be claimed.
    run(&mut db, "alice", "review-x", json!({"kind":"transition_task","task_id":"x","expected_revision":1,"status":"review"}));
    assert_eq!(status(&run(&mut db, "bob", "claim-y2", json!({"kind":"claim_task","task_id":"y","expected_revision":0}))), "applied");
    assert_eq!(status(&run(&mut db, "a", "k3", json!({"kind":"remove_conflict","task_id":"y","conflicts_with":"x"}))), "applied");
    assert_eq!(db.query_row("SELECT count(*) FROM frog_model_conflicts", [], |r| r.get::<_, i64>(0)).unwrap(), 0);
    let kinds: Vec<String> = db.prepare("SELECT kind FROM frog_model_events WHERE kind LIKE 'task.conflict%' ORDER BY sequence").unwrap()
        .query_map([], |r| r.get(0)).unwrap().map(Result::unwrap).collect();
    assert_eq!(kinds, vec!["task.conflict_added", "task.conflict_removed"]);
}

#[test]
fn conflicts_need_two_existing_tasks() {
    let mut db = database();
    run(&mut db, "a", "repo", json!({"kind":"register_repo","repo_id":"repo","title":"Repo"}));
    run(&mut db, "a", "c-x", json!({"kind":"create_task","repo_id":"repo","task_id":"x","title":"x","priority":1}));
    assert_eq!(status(&run(&mut db, "a", "k1", json!({"kind":"add_conflict","task_id":"x","conflicts_with":"nope","reason":null}))), "conflict");
}
