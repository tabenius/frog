#![cfg(feature = "sqlite")]
//! Legacy work state in the projection: conflicts (canonical, merged, verified),
//! assignment history, and findings for what must not be imported silently.
use frog_model::migration_checkpoint::{resume, stage};
use frog_model::migration_projection::project;
use rusqlite::Connection;
use std::path::Path;
use tempfile::tempdir;

fn source(path: &Path) -> Connection {
    let db = Connection::open(path).unwrap();
    db.execute_batch("
        CREATE TABLE repos(repo_path TEXT PRIMARY KEY,name TEXT,repo_key TEXT,created_at TEXT,updated_at TEXT);
        CREATE TABLE tasks(slug TEXT PRIMARY KEY,repo_path TEXT,title TEXT,priority TEXT,workflow_status TEXT,
            assigned_agent TEXT,created_at TEXT,updated_at TEXT,status_confidence_at TEXT);
        CREATE TABLE task_conflicts(task_slug TEXT NOT NULL,conflicts_with_slug TEXT NOT NULL,reason TEXT,created_at TEXT NOT NULL,
            PRIMARY KEY(task_slug,conflicts_with_slug));
        CREATE TABLE task_assignments(id INTEGER PRIMARY KEY AUTOINCREMENT,task_slug TEXT NOT NULL,agent_name TEXT NOT NULL,
            assigned_at TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,notes TEXT);
        CREATE TABLE locks(id INTEGER PRIMARY KEY AUTOINCREMENT,scope_key TEXT NOT NULL,agent_name TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'active',
            started_at TEXT NOT NULL,updated_at TEXT NOT NULL,released_at TEXT);
        INSERT INTO repos VALUES('/r','Repo','repo:one','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('a','/r','A','p1','in_progress','agent-a','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('b','/r','B','p1','todo',NULL,'2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('c','/r','C','p2','todo','agent-c','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('ghost','/nowhere','G','p2','todo',NULL,'2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO task_conflicts VALUES('b','a','same files','2026-10-21T00:00:00+00:00');
        INSERT INTO task_conflicts VALUES('a','b',NULL,'2026-10-20T12:00:00Z');
        INSERT INTO task_conflicts VALUES('c','c','oops','2026-10-20T00:00:00Z');
        INSERT INTO task_conflicts VALUES('c','ghost',NULL,'2026-10-20T00:00:00Z');
        INSERT INTO task_assignments(task_slug,agent_name,assigned_at,active,notes) VALUES('a','agent-z','2026-10-20T01:00:00Z',0,'first try');
        INSERT INTO task_assignments(task_slug,agent_name,assigned_at,active,notes) VALUES('a','agent-a','2026-10-20T02:00:00Z',1,NULL);
        INSERT INTO task_assignments(task_slug,agent_name,assigned_at,active,notes) VALUES('c','agent-x','2026-10-20T03:00:00Z',1,NULL);
        INSERT INTO locks(scope_key,agent_name,status,started_at,updated_at,released_at) VALUES('repo:one','agent-a','active','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z',NULL);
        INSERT INTO locks(scope_key,agent_name,status,started_at,updated_at,released_at) VALUES('repo:one','agent-z','released','2026-10-19T00:00:00Z','2026-10-19T00:00:00Z','2026-10-19T01:00:00Z');
    ").unwrap();
    db
}

#[test]
fn work_state_is_imported_or_reported() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let _source = source(&path);
    let result = project(&path, "chosen", None).unwrap();
    let m = &result.model;
    assert_eq!((m.tasks, m.conflicts, m.history), (3, 1, 3));
    assert_eq!(m.conflicts_source_sha256, m.conflicts_destination_sha256);
    let code = |c: &str| m.findings.iter().filter(|f| f.code == c).map(|f| f.count).sum::<u64>();
    assert_eq!(code("conflict_directions_merged"), 1);
    assert_eq!(code("conflict_with_itself"), 1);
    assert_eq!(code("conflict_endpoint_not_projected"), 1);
    assert_eq!(code("active_lock_blocks_cutover"), 1);
    assert_eq!(code("lock_history_archive_only"), 1);
    assert_eq!(code("assignment_active_differs_from_task"), 1, "c is assigned to agent-c but its active assignment is agent-x");
    let json = serde_json::to_string(&result).unwrap();
    assert!(!json.contains("same files") && !json.contains("first try"));
}

#[test]
fn staged_conflicts_and_assignments_are_verified() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let _source = source(&path);
    let checkpoint = directory.path().join("staging.db");
    stage(&path, "chosen", &checkpoint).unwrap();
    let staged = Connection::open(&checkpoint).unwrap();
    let conflict: (String, String, Option<String>, String) = staged.query_row(
        "SELECT task_id,conflicts_with,reason,created_at FROM frog_model_conflicts", [], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))).unwrap();
    assert_eq!(conflict, ("a".into(), "b".into(), Some("same files".into()), "2026-10-20T12:00:00Z".into()),
        "canonical pair, earliest time, the reason that was given");
    let assignments: Vec<(String, String, Option<String>)> = staged.prepare(
        "SELECT actor,payload,note FROM frog_model_task_history WHERE source='legacy.task_assignments' AND task_id='a' ORDER BY position").unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?))).unwrap().map(Result::unwrap).collect();
    assert_eq!(assignments, vec![("agent-z".into(), "{\"active\":false}".into(), Some("first try".into())), ("agent-a".into(), "{\"active\":true}".into(), None)]);
    drop(staged);
    resume(&path, "chosen", &checkpoint).unwrap();
    Connection::open(&checkpoint).unwrap().execute("UPDATE frog_model_conflicts SET reason='changed'", []).unwrap();
    assert!(resume(&path, "chosen", &checkpoint).is_err(), "a changed conflict must not verify");
}
