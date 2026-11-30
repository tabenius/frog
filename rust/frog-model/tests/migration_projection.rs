#![cfg(feature = "sqlite")]

use frog_model::migration_projection::{project, Projection};
use rusqlite::Connection;
use std::{path::Path,process::Command};
use tempfile::tempdir;

fn source(path: &Path) -> Connection {
    let db = Connection::open(path).unwrap();
    db.execute_batch("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0;
        CREATE TABLE repos(repo_path TEXT PRIMARY KEY,name TEXT,repo_key TEXT,created_at TEXT,updated_at TEXT);
        CREATE TABLE tasks(slug TEXT PRIMARY KEY,repo_path TEXT,title TEXT,priority TEXT,workflow_status TEXT,
            assigned_agent TEXT,created_at TEXT,updated_at TEXT,status_confidence_at TEXT,
            why TEXT,what_text TEXT,roi_note TEXT,source TEXT,external_id TEXT,unknown_metadata BLOB);
        CREATE TABLE task_dependencies(task_slug TEXT,depends_on_slug TEXT,relation TEXT,created_at TEXT);
        INSERT INTO repos VALUES('/private/repository','Original repo','repo:one','2026-10-20T00:00:00+00:00','2026-10-20T01:00:00Z');
        INSERT INTO tasks VALUES('first','/private/repository','Private title','p1','review','source-agent',
            '2026-10-20T00:00:00+00:00','2026-10-20T01:00:00Z','2026-10-20T00:30:00Z',
            'Private why',NULL,'Private ROI','github','owner/repo#1',x'00ff');
        INSERT INTO tasks VALUES('second','/private/repository','Second title','p2','done',NULL,
            '2026-10-20T00:00:00Z','2026-10-20T01:00:00Z','2026-10-20T00:30:00Z',
            NULL,'',NULL,NULL,NULL,x'ff00');
        INSERT INTO task_dependencies VALUES('first','second','depends_on','2026-10-20T00:00:00Z');").unwrap();
    db
}

#[test]
fn projection_executes_and_reconciles_core_rows_while_retaining_full_source() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let snapshot = directory.path().join("snapshot.db");
    let _source = source(&path);
    let before = std::fs::read(&path).unwrap();
    let wal = std::fs::read(directory.path().join("source.db-wal")).unwrap();
    let result = project(&path,"explicit-workspace",Some(&snapshot)).unwrap();
    assert_eq!(result.schema,"frog.migration-projection.v1");
    assert_eq!(result.data_format_version.to_string(),"20261130-3");
    assert_eq!(result.assessment.data_format_version.to_string(),"20261107-2");
    assert_eq!(result.workspace_id,"explicit-workspace");
    assert!(result.preservation.verified);
    assert!(result.model.fields_verified);
    assert!(result.operational_model_populated);
    assert!(!result.ready_to_apply);
    assert!(!result.preservation.operational_parity);
    assert_eq!((result.model.repositories,result.model.tasks,result.model.dependencies,result.model.providers),(1,2,1,1));
    assert_eq!(result.model.initial_revision,0);
    assert_eq!(result.model.source_model_sha256,result.model.destination_model_sha256);
    assert!(result.assessment.fields.iter().any(|f|f.source_column=="unknown_metadata" && f.destination.is_none()));
    let json = serde_json::to_string(&result).unwrap();
    for private in ["Private title","/private/repository","Private why","Private ROI","source-agent","owner/repo#1"] {
        assert!(!json.contains(private),"{private}");
    }
    assert_eq!(std::fs::read(&path).unwrap(),before);
    assert_eq!(std::fs::read(directory.path().join("source.db-wal")).unwrap(),wal);
    assert_eq!(frog_model::migration::inventory(&snapshot,None).unwrap().logical_sha256,result.preservation.logical_sha256);
}

#[test]
fn blocked_becomes_idea_and_rejected_rows_are_explicit() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let db = source(&path);
    db.execute_batch("UPDATE tasks SET workflow_status='blocked' WHERE slug='first';
        UPDATE tasks SET why=zeroblob(8) WHERE slug='second';").unwrap();
    let result = project(&path,"chosen",None).unwrap();
    assert_eq!(result.model.tasks,1);  // `first` (blocked) is imported as idea
    assert_eq!(result.model.skipped_tasks,1);  // `second` has an invalid value and stays archived
    assert_eq!(result.model.skipped_dependencies,1);
    assert!(result.model.findings.iter().any(|f|f.code=="status_blocked_mapped_to_idea" && f.count==1));
    assert_eq!(result.model.findings.iter().filter(|f|f.table=="tasks").map(|f|f.count).sum::<u64>(),2);
    assert_eq!(result.preservation.rows,4);
    assert!(result.preservation.verified);
    assert_eq!(db.query_row("SELECT workflow_status FROM tasks WHERE slug='first'",[],|r|r.get::<_,String>(0)).unwrap(),"blocked");
}

#[test]
fn cli_requires_explicit_workspace_and_only_creates_new_source_snapshots() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let _source = source(&path);
    let binary = env!("CARGO_BIN_EXE_frog-model-migrate");
    let missing = Command::new(binary).args(["project","--source"]).arg(&path).output().unwrap();
    assert!(!missing.status.success());
    let valid = Command::new(binary).args(["project","--source"]).arg(&path)
        .args(["--workspace","chosen"]).output().unwrap();
    assert!(valid.status.success(),"{}",String::from_utf8_lossy(&valid.stderr));
    let result: Projection = serde_json::from_slice(&valid.stdout).unwrap();
    assert!(result.model.fields_verified);
    assert_eq!(result.model.tasks,2);
    assert!(!Command::new(binary).args(["project","--source"]).arg(&path)
        .args(["--workspace","chosen","--destination","forbidden.db"]).output().unwrap().status.success());
    assert!(!Command::new(binary).args(["inventory","--source"]).arg(&path)
        .args(["--workspace","chosen"]).output().unwrap().status.success());
    assert!(project(&path,"invalid/workspace",None).is_err());
    let before = std::fs::read(&path).unwrap();
    assert!(project(&path,"chosen",Some(&path)).is_err());
    assert_eq!(std::fs::read(&path).unwrap(),before);
}

#[test]
fn unknown_dependency_creation_times_are_retained_as_null_and_edges_still_gate_work() {
    for missing_column in [false, true] {
        let directory = tempdir().unwrap();
        let path = directory.path().join("source.db");
        let db = source(&path);
        db.execute_batch("UPDATE tasks SET workflow_status='todo',assigned_agent=NULL;
            UPDATE task_dependencies SET created_at=NULL;").unwrap();
        if missing_column { db.execute_batch("ALTER TABLE task_dependencies DROP COLUMN created_at").unwrap(); }
        let checkpoint = directory.path().join("checkpoint.db");
        let report = frog_model::migration_checkpoint::stage(&path,"chosen",&checkpoint).unwrap();
        assert_eq!(report.projection.model.dependencies,1);
        assert_eq!(report.projection.model.skipped_dependencies,0);
        assert!(report.projection.model.findings.iter().any(|f| f.code=="dependency_creation_time_unknown" && f.count==1));
        let mut destination = Connection::open(&checkpoint).unwrap();
        destination.pragma_update(None,"foreign_keys","ON").unwrap();
        let timestamp: Option<String> = destination.query_row("SELECT source_created_at FROM frog_migration_dependency_origins",[],|r|r.get(0)).unwrap();
        assert_eq!(timestamp,None);
        let board = frog_model::sqlite::execute(&mut destination,frog_model::Request {
            workspace_id:"chosen".into(),actor:"reader".into(),operation_id:"read".into(),
            command:frog_model::Command::Board { repo_id:None,limit:100,after:None },
        }).unwrap();
        let task = board["items"].as_array().unwrap().iter().find(|t|t["id"]=="first").unwrap();
        assert_eq!(task["lane"],"blocked");
        assert_eq!(task["unmet_dependencies"],serde_json::json!(["second"]));
        assert!(frog_model::migration_checkpoint::resume(&path,"chosen",&checkpoint).unwrap().checkpoint_verified);
    }
}

#[test]
fn invalid_known_dependency_times_are_not_reclassified_as_unknown() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let db = source(&path);
    db.execute_batch("UPDATE task_dependencies SET created_at='not-a-timestamp'").unwrap();
    let report = project(&path,"chosen",None).unwrap();
    assert_eq!(report.model.dependencies,0);
    assert_eq!(report.model.skipped_dependencies,1);
    assert!(!report.model.findings.iter().any(|f|f.code=="dependency_creation_time_unknown"));
    assert!(report.preservation.verified);
}
