#![cfg(feature = "sqlite")]
//! Legacy task history (task_status_history + task-scoped event_log) imported into
//! frog_model_task_history: order, provenance, findings, privacy, tamper detection.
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
        CREATE TABLE task_status_history(id INTEGER PRIMARY KEY AUTOINCREMENT,task_slug TEXT NOT NULL,workflow_status TEXT,
            git_status TEXT,note TEXT,changed_at TEXT NOT NULL);
        CREATE TABLE event_log(id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT NOT NULL,kind TEXT NOT NULL,repo_path TEXT,
            task_slug TEXT,actor TEXT,summary TEXT NOT NULL,payload_json TEXT NOT NULL DEFAULT '{}',origin_box_id TEXT,origin_host TEXT);
        INSERT INTO repos VALUES('/private/repo','Repo','repo:one','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('alpha','/private/repo','Private alpha','p1','review','agent-a','2026-10-20T00:00:00Z','2026-10-21T00:00:00Z','2026-10-21T00:00:00Z');
        INSERT INTO tasks VALUES('beta','/private/repo','Beta','p2','todo',NULL,'2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('ghost','/unknown/repo','Not projected','p2','todo',NULL,'2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        -- alpha: created, claimed, review; one status-history row ties an event at the same second
        INSERT INTO event_log(created_at,kind,repo_path,task_slug,actor,summary,payload_json,origin_box_id,origin_host)
            VALUES('2026-10-20T00:00:00+00:00','task.created','/private/repo','alpha','agent-a','Private summary','{\"title\":\"Private alpha\"}','box-1','host-1');
        INSERT INTO event_log(created_at,kind,repo_path,task_slug,actor,summary,payload_json) VALUES('2026-10-20T10:00:00Z','task.claimed','/private/repo','alpha','agent-a','claimed','{}');
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('alpha','in_progress','dirty','Private note','2026-10-20T10:00:00Z');
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('alpha','review','clean',NULL,'2026-10-21T00:00:00+00:00');
        INSERT INTO event_log(created_at,kind,repo_path,task_slug,actor,summary,payload_json) VALUES('2026-10-20T05:00:00Z','task.created','/private/repo','beta','agent-b','created','{}');
        -- not task history: a global command, and history of a task that is not projected
        INSERT INTO event_log(created_at,kind,repo_path,task_slug,actor,summary,payload_json) VALUES('2026-10-20T06:00:00Z','frog.command',NULL,NULL,'xyzzy','frog list','{}');
        INSERT INTO event_log(created_at,kind,repo_path,task_slug,actor,summary,payload_json) VALUES('2026-10-20T07:00:00Z','task.created',NULL,'ghost','agent-c','ghost','{}');
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('ghost','todo',NULL,NULL,'2026-10-20T07:00:00Z');
    ").unwrap();
    db
}

#[test]
fn history_is_imported_in_order_with_findings_and_no_private_content_in_the_report() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let _source = source(&path);
    let result = project(&path, "chosen", None).unwrap();
    assert!(result.model.fields_verified);
    assert_eq!((result.model.tasks, result.model.history, result.model.skipped_history), (2, 5, 2));
    assert_eq!(result.model.history_source_sha256, result.model.history_destination_sha256);
    let code = |c: &str| result.model.findings.iter().filter(|f| f.code == c).map(|f| f.count).sum::<u64>();
    assert_eq!(code("history_task_not_projected"), 2);
    assert_eq!(code("event_without_task_archive_only"), 1);
    let json = serde_json::to_string(&result).unwrap();
    for private in ["Private alpha", "Private summary", "Private note", "/private/repo", "host-1"] {
        assert!(!json.contains(private), "{private}");
    }
}

#[test]
fn staged_history_is_ordered_with_provenance_and_tampering_is_refused() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let _source = source(&path);
    let checkpoint = directory.path().join("staging.db");
    stage(&path, "chosen", &checkpoint).unwrap();
    let staged = Connection::open(&checkpoint).unwrap();
    let rows: Vec<(String, i64, String, String, String)> = staged.prepare(
        "SELECT task_id,position,kind,source,at FROM frog_model_task_history WHERE workspace_id='chosen' ORDER BY task_id,position").unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))).unwrap().map(Result::unwrap).collect();
    let view: Vec<(&str, i64, &str)> = rows.iter().map(|(t, p, k, _, _)| (t.as_str(), *p, k.as_str())).collect();
    // Same second: status history (source order 0) before the event-log row.
    assert_eq!(view, vec![("alpha", 1, "task.created"), ("alpha", 2, "status_history"), ("alpha", 3, "task.claimed"),
                          ("alpha", 4, "status_history"), ("beta", 1, "task.created")]);
    assert!(rows.iter().all(|(_, _, _, _, at)| at.ends_with('Z')), "timestamps normalized to UTC");
    let (box_id, payload): (String, String) = staged.query_row(
        "SELECT origin_box,payload FROM frog_model_task_history WHERE task_id='alpha' AND position=1", [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
    assert_eq!((box_id.as_str(), payload.as_str()), ("box-1", "{\"title\":\"Private alpha\"}"));
    let provenance: (String, i64) = staged.query_row("SELECT mapping_version,rows FROM frog_migration_history_import", [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
    assert_eq!(provenance, ("20261130-3".into(), 5));
    drop(staged);
    resume(&path, "chosen", &checkpoint).unwrap();
    Connection::open(&checkpoint).unwrap().execute("UPDATE frog_model_task_history SET actor='mallory' WHERE task_id='beta'", []).unwrap();
    assert!(resume(&path, "chosen", &checkpoint).is_err(), "a changed history row must not verify");
}

#[test]
fn the_planner_reads_history_in_pages() {
    let mut db = Connection::open_in_memory().unwrap();
    db.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
    db.execute_batch(frog_model::MIGRATION).unwrap();
    db.execute_batch(frog_model::SERVICE_MIGRATION).unwrap();
    frog_model::sqlite::upgrade_idea_schema(&mut db, "frog_model_").unwrap();
    db.execute_batch("INSERT INTO frog_model_workspaces VALUES('w','W');
        INSERT INTO frog_model_operations(workspace_id,operation_id,request_key,status) VALUES('w','seed','seed','applied');
        INSERT INTO frog_model_repos VALUES('w','repo','Repo','seed');
        INSERT INTO frog_model_tasks(workspace_id,task_id,repo_id,title,priority,status,revision,last_operation_id) VALUES('w','t','repo','T',1,'todo',0,'seed');
        INSERT INTO frog_model_task_history(workspace_id,task_id,position,source,source_row,at,kind,actor) VALUES
          ('w','t',1,'legacy.event_log',10,'2026-10-20T00:00:00Z','task.created','a'),
          ('w','t',2,'legacy.task_status_history',3,'2026-10-21T00:00:00Z','status_history',NULL),
          ('w','t',3,'legacy.event_log',11,'2026-10-22T00:00:00Z','task.claimed','b');").unwrap();
    let mut read = |after: Option<&str>| {
        let request = serde_json::from_value(serde_json::json!({"workspace_id":"w","actor":"r","operation_id":"read",
            "command":{"kind":"task_history","task_id":"t","limit":2,"after":after}})).unwrap();
        frog_model::sqlite::execute(&mut db, request).unwrap()
    };
    let first = read(None);
    assert_eq!(first["kind"], "task_history");
    assert_eq!(first["items"].as_array().unwrap().iter().map(|r| r["position"].as_i64().unwrap()).collect::<Vec<_>>(), vec![1, 2]);
    let second = read(Some("2"));
    assert_eq!(second["items"][0]["kind"], "task.claimed");
    assert_eq!(second["items"].as_array().unwrap().len(), 1);
}
