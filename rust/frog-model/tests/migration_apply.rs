#![cfg(feature = "sqlite")]
//! Explicit apply: a verified checkpoint becomes a new model database that a server can use.
use frog_model::migration_apply::apply;
use frog_model::migration_checkpoint::stage;
use rusqlite::Connection;
use serde_json::json;
use std::path::Path;
use tempfile::tempdir;

fn source(path: &Path, active_lock: bool) {
    let db = Connection::open(path).unwrap();
    db.execute_batch("
        CREATE TABLE repos(repo_path TEXT PRIMARY KEY,name TEXT,repo_key TEXT,created_at TEXT,updated_at TEXT);
        CREATE TABLE tasks(slug TEXT PRIMARY KEY,repo_path TEXT,title TEXT,priority TEXT,workflow_status TEXT,
            assigned_agent TEXT,created_at TEXT,updated_at TEXT,status_confidence_at TEXT);
        CREATE TABLE task_conflicts(task_slug TEXT NOT NULL,conflicts_with_slug TEXT NOT NULL,reason TEXT,created_at TEXT NOT NULL,
            PRIMARY KEY(task_slug,conflicts_with_slug));
        CREATE TABLE task_status_history(id INTEGER PRIMARY KEY AUTOINCREMENT,task_slug TEXT NOT NULL,workflow_status TEXT,
            git_status TEXT,note TEXT,changed_at TEXT NOT NULL);
        CREATE TABLE locks(id INTEGER PRIMARY KEY AUTOINCREMENT,scope_key TEXT NOT NULL,agent_name TEXT NOT NULL,status TEXT NOT NULL,
            started_at TEXT NOT NULL,updated_at TEXT NOT NULL,released_at TEXT);
        INSERT INTO repos VALUES('/r','Repo','repo:one','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO repos VALUES('/r/node_modules/x','x','repo:one','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('a','/r','A','p1','in_progress','agent-a','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('b','/r/node_modules/x','B','p1','todo',NULL,'2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO task_conflicts VALUES('a','b','same files','2026-10-20T00:00:00Z');
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('a','in_progress',NULL,NULL,'2026-10-20T00:00:00Z');
        INSERT INTO locks(scope_key,agent_name,status,started_at,updated_at,released_at) VALUES('repo:one','agent-a','released','2026-10-19T00:00:00Z','2026-10-19T00:00:00Z','2026-10-19T01:00:00Z');
    ").unwrap();
    if active_lock {
        db.execute_batch("INSERT INTO locks(scope_key,agent_name,status,started_at,updated_at,released_at) VALUES('repo:one','agent-a','active','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z',NULL);").unwrap();
    }
}

#[test]
fn a_verified_checkpoint_becomes_a_working_model_database() {
    let dir = tempdir().unwrap();
    let (src, ckpt, target) = (dir.path().join("source.db"), dir.path().join("staging.db"), dir.path().join("model.db"));
    source(&src, false);
    stage(&src, "legacy", &ckpt).unwrap();
    let report = apply(&src, "legacy", &ckpt, &target).unwrap();
    assert!(report.target_verified);
    assert!(report.ready_for_cutover, "only documented rules: {:?}", report.blockers);
    assert!(report.documented.iter().any(|f| f.code == "repository_paths_merged"));
    let rows = |name: &str| report.tables.iter().find(|t| t.name == name).map(|t| t.rows).unwrap();
    assert_eq!((rows("frog_model_repos"), rows("frog_model_tasks"), rows("frog_model_conflicts"), rows("frog_model_task_history")), (1, 2, 1, 1));
    #[cfg(unix)]
    { use std::os::unix::fs::PermissionsExt; assert_eq!(std::fs::metadata(&target).unwrap().permissions().mode() & 0o777, 0o600); }
    let mut db = Connection::open(&target).unwrap();
    db.execute_batch("PRAGMA foreign_keys=ON").unwrap();
    let (title, applied): (String, String) = db.query_row("SELECT w.title,a.workspace_id FROM frog_model_workspaces w, frog_migration_applied a", [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
    assert_eq!((title.as_str(), applied.as_str()), ("Imported from legacy Frog", "legacy"));
    // The server can use it: reads work, and a conflict still gates a claim.
    let run = |db: &mut Connection, actor: &str, op: &str, command: serde_json::Value| {
        let request = serde_json::from_value(json!({"workspace_id":"legacy","actor":actor,"operation_id":op,"command":command})).unwrap();
        frog_model::sqlite::execute(db, request).unwrap()
    };
    let board = run(&mut db, "r", "read", json!({"kind":"board","repo_id":null,"limit":50,"after":null}));
    let b = board["items"].as_array().unwrap().iter().find(|r| r["id"] == "b").unwrap().clone();
    assert_eq!((b["repository"].as_str(), b["lane"].as_str()), (Some("repo:one"), Some("blocked")));
    assert_eq!(run(&mut db, "bob", "claim-b", json!({"kind":"claim_task","task_id":"b","expected_revision":0}))["items"][0]["status"], "conflict");
    assert_eq!(run(&mut db, "r", "read", json!({"kind":"task_history","task_id":"a","limit":10,"after":null}))["items"].as_array().unwrap().len(), 1);
}

#[test]
fn an_active_legacy_lock_blocks_the_cutover() {
    let dir = tempdir().unwrap();
    let (src, ckpt, target) = (dir.path().join("source.db"), dir.path().join("staging.db"), dir.path().join("model.db"));
    source(&src, true);
    stage(&src, "legacy", &ckpt).unwrap();
    let report = apply(&src, "legacy", &ckpt, &target).unwrap();
    assert!(report.target_verified);
    assert!(!report.ready_for_cutover);
    assert_eq!(report.blockers.iter().map(|f| f.code.as_str()).collect::<Vec<_>>(), vec!["active_lock_blocks_cutover"]);
}

#[test]
fn apply_never_overwrites_and_refuses_a_changed_checkpoint() {
    let dir = tempdir().unwrap();
    let (src, ckpt, target) = (dir.path().join("source.db"), dir.path().join("staging.db"), dir.path().join("model.db"));
    source(&src, false);
    stage(&src, "legacy", &ckpt).unwrap();
    std::fs::write(&target, b"existing").unwrap();
    assert!(apply(&src, "legacy", &ckpt, &target).is_err());
    assert_eq!(std::fs::read(&target).unwrap(), b"existing");
    assert!(apply(&src, "legacy", &ckpt, &ckpt).is_err(), "never onto the checkpoint itself");
    let other = dir.path().join("other.db");
    Connection::open(&ckpt).unwrap().execute("UPDATE frog_model_tasks SET title='tampered' WHERE task_id='a'", []).unwrap();
    assert!(apply(&src, "legacy", &ckpt, &other).is_err());
    assert!(!other.exists(), "nothing is written when verification fails");
}
