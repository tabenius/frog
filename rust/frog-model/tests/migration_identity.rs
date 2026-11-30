#![cfg(feature = "sqlite")]
//! Tasks without a legacy repository are imported into `legacy:unscoped`, with history.
use frog_model::migration_checkpoint::stage;
use rusqlite::Connection;
use tempfile::tempdir;

#[test]
fn unscoped_tasks_are_imported_into_one_explicit_repository() {
    let directory = tempdir().unwrap();
    let path = directory.path().join("source.db");
    let db = Connection::open(&path).unwrap();
    db.execute_batch("
        CREATE TABLE repos(repo_path TEXT PRIMARY KEY,name TEXT,repo_key TEXT,created_at TEXT,updated_at TEXT);
        CREATE TABLE tasks(slug TEXT PRIMARY KEY,repo_path TEXT,title TEXT,priority TEXT,workflow_status TEXT,
            assigned_agent TEXT,created_at TEXT,updated_at TEXT,status_confidence_at TEXT);
        CREATE TABLE task_status_history(id INTEGER PRIMARY KEY AUTOINCREMENT,task_slug TEXT NOT NULL,workflow_status TEXT,
            git_status TEXT,note TEXT,changed_at TEXT NOT NULL);
        INSERT INTO repos VALUES('/r','Repo','repo:one','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('scoped','/r','S','p1','todo',NULL,'2026-10-20T00:00:00Z','2026-10-20T00:00:00Z','2026-10-20T00:00:00Z');
        INSERT INTO tasks VALUES('loose','NULL-placeholder','L','p2','done',NULL,'2026-10-18T00:00:00Z','2026-10-21T00:00:00Z','2026-10-21T00:00:00Z');
        UPDATE tasks SET repo_path=NULL WHERE slug='loose';
        INSERT INTO task_status_history(task_slug,workflow_status,git_status,note,changed_at) VALUES('loose','done','clean',NULL,'2026-10-21T00:00:00Z');
    ").unwrap();
    drop(db);
    let checkpoint = directory.path().join("staging.db");
    let staged = stage(&path, "chosen", &checkpoint).unwrap();
    assert_eq!((staged.projection.model.repositories, staged.projection.model.tasks, staged.projection.model.history), (2, 2, 1));
    assert!(staged.projection.model.findings.iter().any(|f| f.code == "task_repository_unscoped" && f.count == 1));
    let db = Connection::open(&checkpoint).unwrap();
    let repo: (String, String) = db.query_row("SELECT t.repo_id,r.title FROM frog_model_tasks t JOIN frog_model_repos r USING(workspace_id,repo_id) WHERE t.task_id='loose'",
        [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
    assert_eq!(repo, ("legacy:unscoped".into(), "Unscoped (legacy)".into()));
}
