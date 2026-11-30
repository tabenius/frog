#![cfg(feature = "sqlite")]
//! Merge import: legacy data added to a live model; the live model stays authoritative.
use frog_model::migration_checkpoint::stage;
use frog_model::migration_merge::merge;
use rusqlite::Connection;
use serde_json::json;
use std::path::Path;
use tempfile::tempdir;

fn live(path: &Path) {
    let mut db = Connection::open(path).unwrap();
    db.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
    db.execute_batch(frog_model::MIGRATION).unwrap();
    db.execute_batch(frog_model::SERVICE_MIGRATION).unwrap();
    frog_model::sqlite::upgrade_idea_schema(&mut db, "frog_model_").unwrap();
    db.execute_batch("INSERT INTO frog_model_workspaces VALUES('local','Local')").unwrap();
    let mut run = |op: &str, command: serde_json::Value| {
        let request = serde_json::from_value(json!({"workspace_id":"local","actor":"local-client","operation_id":op,"command":command})).unwrap();
        frog_model::sqlite::execute(&mut db, request).unwrap();
    };
    run("r1", json!({"kind":"register_repo","repo_id":"repo:one","title":"Repo one"}));
    for (t, s) in [("a", "todo"), ("live-only", "todo")] {
        run(&format!("c-{t}"), json!({"kind":"create_task","repo_id":"repo:one","task_id":t,"title":format!("live {t}"),"priority":1,"initial_status":s}));
    }
    run("e1", json!({"kind":"add_dependency","task_id":"live-only","depends_on":"a"}));
    run("p1", json!({"kind":"provider_import","source":"github","external_id":"owner/repo#1","repo_id":"repo:one","task_id":"d",
        "title":"live d","priority":1,"status":"todo","expected_revision":null,"why":null,"what_text":null}));
}

fn legacy(path: &Path) {
    let db = Connection::open(path).unwrap();
    db.execute_batch("
        CREATE TABLE repos(repo_path TEXT PRIMARY KEY,name TEXT,repo_key TEXT,created_at TEXT,updated_at TEXT);
        CREATE TABLE tasks(slug TEXT PRIMARY KEY,repo_path TEXT,title TEXT,priority TEXT,workflow_status TEXT,
            assigned_agent TEXT,created_at TEXT,updated_at TEXT,status_confidence_at TEXT,source TEXT,external_id TEXT);
        CREATE TABLE task_dependencies(task_slug TEXT,depends_on_slug TEXT,relation TEXT,created_at TEXT);
        CREATE TABLE task_conflicts(task_slug TEXT NOT NULL,conflicts_with_slug TEXT NOT NULL,reason TEXT,created_at TEXT NOT NULL);
        CREATE TABLE task_status_history(id INTEGER PRIMARY KEY AUTOINCREMENT,task_slug TEXT NOT NULL,workflow_status TEXT,git_status TEXT,note TEXT,changed_at TEXT NOT NULL);
        INSERT INTO repos VALUES('/one','Repo one','repo:one','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z');
        INSERT INTO repos VALUES('/two','Repo two','repo:two','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z');
        INSERT INTO tasks VALUES('a','/one','legacy a','p1','in_progress','agent-x','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z',NULL,NULL);
        INSERT INTO tasks VALUES('d','/one','live d','p1','todo',NULL,'2026-10-01T00:00:00Z','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z',NULL,NULL);
        INSERT INTO tasks VALUES('b','/two','legacy b','p2','todo',NULL,'2026-10-01T00:00:00Z','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z','github','owner/repo#1');
        INSERT INTO tasks VALUES('c','/one','legacy c','p3','todo',NULL,'2026-10-01T00:00:00Z','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z',NULL,NULL);
        INSERT INTO task_dependencies VALUES('d','a','depends_on','2026-10-01T00:00:00Z');
        INSERT INTO task_dependencies VALUES('c','a','depends_on','2026-10-01T00:00:00Z');
        INSERT INTO task_conflicts VALUES('a','b','same files','2026-10-01T00:00:00Z');
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('a','in_progress',NULL,NULL,'2026-10-01T00:00:00Z');
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('b','todo',NULL,NULL,'2026-10-01T00:00:00Z');
    ").unwrap();
}

#[test]
fn legacy_data_is_added_and_the_live_model_stays_authoritative() {
    let dir = tempdir().unwrap();
    let (live_db, src, ckpt, target) = (dir.path().join("live.db"), dir.path().join("legacy.db"), dir.path().join("staging.db"), dir.path().join("merged.db"));
    live(&live_db);
    legacy(&src);
    let provider: i64 = Connection::open(&live_db).unwrap().query_row("SELECT count(*) FROM frog_model_provider_items WHERE task_id='d'", [], |r| r.get(0)).unwrap();
    assert_eq!(provider, 1, "fixture: live d holds the provider identity");
    let live_before = std::fs::read(&live_db).unwrap();
    stage(&src, "local", &ckpt).unwrap();
    let report = merge(&src, "local", &ckpt, &live_db, &target).unwrap();
    assert!(report.target_verified && report.live_rows_unchanged);
    assert_eq!(std::fs::read(&live_db).unwrap(), live_before, "the live database is never written");
    let added = |t: &str| report.added.get(t).copied().unwrap_or(0);
    assert_eq!((added("frog_model_repos"), added("frog_model_tasks"), added("frog_model_dependencies"), added("frog_model_conflicts"), added("frog_model_task_history")),
               (1, 2, 1, 1, 2), "{:?}", report.added);
    assert_eq!(added("frog_model_provider_items"), 0);
    let kept = |k: &str| report.kept_live.get(k).copied().unwrap_or(0);
    assert_eq!((kept("task_already_live"), kept("dependency_between_live_tasks"), kept("provider_identity_in_use")), (2, 1, 1), "{:?}", report.kept_live);
    assert!(report.differences.iter().any(|d| d.task_id == "a" && d.field == "status" && d.live.as_deref() == Some("todo") && d.legacy.as_deref() == Some("in_progress")));
    assert!(report.differences.iter().any(|d| d.task_id == "a" && d.field == "title" && d.live.is_none()), "titles are flagged, not printed");
    let db = Connection::open(&target).unwrap();
    let a: (String, Option<String>) = db.query_row("SELECT status,assignee FROM frog_model_tasks WHERE task_id='a'", [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
    assert_eq!(a, ("todo".into(), None), "live's version of a task it already had is kept");
    let edges: Vec<(String, String)> = db.prepare("SELECT task_id,depends_on FROM frog_model_dependencies ORDER BY 1").unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?))).unwrap().map(Result::unwrap).collect();
    assert_eq!(edges, vec![("c".into(), "a".into()), ("live-only".into(), "a".into())], "legacy edge d→a between live tasks is not resurrected");
    // A second merge into the merged result is refused.
    assert!(merge(&src, "local", &ckpt, &target, &dir.path().join("again.db")).is_err());
}

#[test]
fn merge_refuses_an_existing_target_and_a_changed_checkpoint() {
    let dir = tempdir().unwrap();
    let (live_db, src, ckpt, target) = (dir.path().join("live.db"), dir.path().join("legacy.db"), dir.path().join("staging.db"), dir.path().join("merged.db"));
    live(&live_db);
    legacy(&src);
    stage(&src, "local", &ckpt).unwrap();
    std::fs::write(&target, b"existing").unwrap();
    assert!(merge(&src, "local", &ckpt, &live_db, &target).is_err());
    assert_eq!(std::fs::read(&target).unwrap(), b"existing");
    Connection::open(&ckpt).unwrap().execute("UPDATE frog_model_tasks SET title='tampered' WHERE task_id='b'", []).unwrap();
    assert!(merge(&src, "local", &ckpt, &live_db, &dir.path().join("other.db")).is_err());
}
