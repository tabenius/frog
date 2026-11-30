//! Explicit apply: a verified staging checkpoint becomes a NEW operational model database.
//!
//! `apply` re-verifies the checkpoint against the explicit reviewed source (`resume`),
//! builds the target with exactly the schema the model server creates on start, copies
//! every operational `frog_model_*` table from the checkpoint in one transaction,
//! compares per-table fingerprints, then writes the target exclusively (never an existing
//! file or symlink; mode 0600) and verifies the persisted file. The live database is
//! never touched: switching a server to the target is a separate, deliberate cutover.
//!
//! The report separates documented import rules from blockers. Any finding that is not a
//! documented rule (including codes this build does not know) blocks a cutover.
use crate::{migration, migration_checkpoint, migration_projection::Finding};
use rusqlite::{types::ValueRef, Connection};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::path::Path;

pub const DATA_FORMAT: &str = "20261130-5";
const SCHEMA: &str = "frog.migration-apply.v1";
pub const WORKSPACE_TITLE: &str = "Imported from legacy Frog";

/// Findings that are documented import rules (docs/MODEL-MIGRATION.md), not losses.
pub const DOCUMENTED_RULES: &[&str] = &[
    "repository_paths_merged",          // one model repository per git identity
    "task_repository_unscoped",         // tasks without a repository → legacy:unscoped
    "status_blocked_mapped_to_idea",    // the model has no manual block
    "conflict_directions_merged",       // conflicts are symmetric
    "dependency_creation_time_unknown", // kept as NULL, never invented
    "dependency_relation_not_supported",// informs/supersedes: archive-only
    "event_without_task_archive_only",  // global events: archive-only
    "lock_history_archive_only",        // released locks: archive-only
];

#[derive(Debug, Serialize, Deserialize, PartialEq, Eq, Clone)]
#[serde(deny_unknown_fields)]
pub struct TableCopy {
    pub name: String,
    pub rows: u64,
    pub sha256: String,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Applied {
    pub schema: String,
    pub data_format_version: crate::data_format::DataFormatVersion,
    pub workspace_id: String,
    pub source_sha256: String,
    pub checkpoint_logical_sha256: String,
    pub tables: Vec<TableCopy>,
    pub target_verified: bool,
    pub documented: Vec<Finding>,
    pub blockers: Vec<Finding>,
    pub ready_for_cutover: bool,
    pub cutover_steps: Vec<String>,
}

fn error(error: rusqlite::Error) -> String {
    format!("migration apply failed: {error}")
}

/// The schema a model server creates on start (bin/server.rs), for a fresh database.
fn target_schema() -> Result<Connection, String> {
    let mut db = Connection::open_in_memory().map_err(error)?;
    db.execute_batch("PRAGMA foreign_keys=ON;").map_err(error)?;
    db.execute_batch(crate::MIGRATION).map_err(error)?;
    db.execute_batch(crate::SERVICE_MIGRATION).map_err(error)?;
    crate::sqlite::upgrade_idea_schema(&mut db, "frog_model_")?;
    Ok(db)
}

/// Operational tables of the target; the schema-version table is the target's own.
fn operational_tables(db: &Connection) -> Result<Vec<String>, String> {
    db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'frog\\_model\\_%' ESCAPE '\\' AND name!='frog_model_schema' ORDER BY name")
        .map_err(error)?
        .query_map([], |r| r.get(0)).map_err(error)?
        .collect::<Result<_, _>>().map_err(error)
}

fn columns(db: &Connection, table: &str) -> Result<Vec<String>, String> {
    db.prepare("SELECT name FROM pragma_table_info(?1) ORDER BY cid").map_err(error)?
        .query_map([table], |r| r.get(0)).map_err(error)?
        .collect::<Result<_, _>>().map_err(error)
}

fn has_table(db: &Connection, table: &str) -> Result<bool, String> {
    db.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)", [table], |r| r.get(0)).map_err(error)
}

fn cell(value: ValueRef<'_>) -> serde_json::Value {
    match value {
        ValueRef::Null => serde_json::json!(["null"]),
        ValueRef::Integer(i) => serde_json::json!(["integer", i]),
        ValueRef::Real(f) => serde_json::json!(["real", f.to_bits()]),
        ValueRef::Text(t) => serde_json::json!(["text", String::from_utf8_lossy(t)]),
        ValueRef::Blob(b) => serde_json::json!(["blob", format!("{:x}", Sha256::digest(b))]),
    }
}

/// Order-independent typed fingerprint of `columns` of `table`.
fn fingerprint(db: &Connection, table: &str, columns: &[String]) -> Result<TableCopy, String> {
    let list = columns.iter().map(|c| format!("\"{c}\"")).collect::<Vec<_>>().join(",");
    let mut statement = db.prepare(&format!("SELECT {list} FROM \"{table}\"")).map_err(error)?;
    let mut rows = statement.query([]).map_err(error)?;
    let mut digests = Vec::new();
    while let Some(row) = rows.next().map_err(error)? {
        let values: Vec<_> = (0..columns.len()).map(|i| row.get_ref(i).map(cell)).collect::<Result<_, _>>().map_err(error)?;
        digests.push(Sha256::digest(serde_json::to_vec(&(columns, values)).map_err(|e| e.to_string())?).to_vec());
    }
    digests.sort_unstable();
    let mut hash = Sha256::new();
    hash.update(b"frog.migration.applied-table.v1\0");
    hash.update(table.as_bytes());
    hash.update((digests.len() as u64).to_be_bytes());
    for digest in &digests { hash.update(digest); }
    Ok(TableCopy { name: table.into(), rows: digests.len() as u64, sha256: format!("{:x}", hash.finalize()) })
}

/// Copy the checkpoint's operational tables into a fresh target; returns per-table fingerprints.
fn copy(staged: &Connection, target: &mut Connection) -> Result<Vec<TableCopy>, String> {
    let tables = operational_tables(target)?;
    target.execute_batch("PRAGMA foreign_keys=OFF;").map_err(error)?;  // copy order vs. FKs; checked below
    let transaction = target.transaction().map_err(error)?;
    let mut copies = Vec::new();
    for table in &tables {
        let target_columns = columns(&transaction, table)?;
        let count: i64 = transaction.query_row(&format!("SELECT count(*) FROM \"{table}\""), [], |r| r.get(0)).map_err(error)?;
        if count != 0 { return Err(format!("fresh target table {table} is not empty")); }
        if !has_table(staged, table)? { copies.push(fingerprint(&transaction, table, &target_columns)?); continue; }
        let staged_columns = columns(staged, table)?;
        if staged_columns != target_columns {
            return Err(format!("checkpoint table {table} does not have the server's columns"));
        }
        let list = target_columns.iter().map(|c| format!("\"{c}\"")).collect::<Vec<_>>().join(",");
        let marks = (1..=target_columns.len()).map(|i| format!("?{i}")).collect::<Vec<_>>().join(",");
        let mut insert = transaction.prepare(&format!("INSERT INTO \"{table}\"({list}) VALUES({marks})")).map_err(error)?;
        let mut select = staged.prepare(&format!("SELECT {list} FROM \"{table}\"")).map_err(error)?;
        let mut rows = select.query([]).map_err(error)?;
        while let Some(row) = rows.next().map_err(error)? {
            let values: Vec<rusqlite::types::Value> = (0..target_columns.len()).map(|i| row.get(i)).collect::<Result<_, _>>().map_err(error)?;
            insert.execute(rusqlite::params_from_iter(values)).map_err(error)?;
        }
        let from = fingerprint(staged, table, &target_columns)?;
        let to = fingerprint(&transaction, table, &target_columns)?;
        if from != to { return Err(format!("table {table} differs after copy")); }
        copies.push(to);
    }
    let violations = transaction.prepare("PRAGMA foreign_key_check").map_err(error)?.query_map([], |_| Ok(())).map_err(error)?.count();
    if violations != 0 { return Err("copied model has foreign-key violations".into()); }
    transaction.execute("UPDATE frog_model_workspaces SET title=?1", [WORKSPACE_TITLE]).map_err(error)?;
    transaction.commit().map_err(error)?;
    target.execute_batch("PRAGMA foreign_keys=ON;").map_err(error)?;
    Ok(copies)
}

fn receipt(db: &Connection, report: &Applied) -> Result<(), String> {
    db.execute_batch("CREATE TABLE frog_migration_applied(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema TEXT NOT NULL, data_format_version TEXT NOT NULL,
        workspace_id TEXT NOT NULL, source_sha256 TEXT NOT NULL, checkpoint_logical_sha256 TEXT NOT NULL,
        applied_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))) STRICT;").map_err(error)?;
    db.execute("INSERT INTO frog_migration_applied(singleton,schema,data_format_version,workspace_id,source_sha256,checkpoint_logical_sha256) VALUES(1,?1,?2,?3,?4,?5)",
        rusqlite::params![SCHEMA, DATA_FORMAT, report.workspace_id, report.source_sha256, report.checkpoint_logical_sha256]).map_err(error)?;
    Ok(())
}

/// Verify the written target: integrity, foreign keys, schema version, every table as built.
fn verify_target(path: &Path, expected: &[TableCopy]) -> Result<(), String> {
    let db = migration::capture(path)?;
    let integrity: String = db.query_row("PRAGMA integrity_check", [], |r| r.get(0)).map_err(error)?;
    let violations = db.prepare("PRAGMA foreign_key_check").map_err(error)?.query_map([], |_| Ok(())).map_err(error)?.count();
    let version: i64 = db.query_row("SELECT version FROM frog_model_schema", [], |r| r.get(0)).map_err(error)?;
    if integrity != "ok" || violations != 0 || version != 2 { return Err("written target failed integrity, foreign-key or schema checks".into()); }
    for table in expected {
        if table.name == "frog_model_workspaces" { continue; }  // retitled after the comparison
        let actual = fingerprint(&db, &table.name, &columns(&db, &table.name)?)?;
        if &actual != table { return Err(format!("written target table {} differs", table.name)); }
    }
    Ok(())
}

pub fn apply(source: &Path, workspace: &str, checkpoint: &Path, target: &Path) -> Result<Applied, String> {
    let verified = migration_checkpoint::resume(source, workspace, checkpoint)?;
    let staged = migration::capture(checkpoint)?;
    let mut built = target_schema()?;
    let tables = copy(&staged, &mut built)?;
    // A finding that affects no rows (e.g. a legacy table that does not exist) is no loss.
    let (documented, blockers): (Vec<Finding>, Vec<Finding>) = verified.projection.model.findings.iter()
        .filter(|f| f.count > 0).cloned()
        .partition(|f| DOCUMENTED_RULES.contains(&f.code.as_str()));
    let mut report = Applied {
        schema: SCHEMA.into(), data_format_version: DATA_FORMAT.parse()?, workspace_id: workspace.into(),
        source_sha256: verified.projection.preservation.snapshot_sha256.clone(),
        checkpoint_logical_sha256: verified.checkpoint_logical_sha256.clone(),
        tables, target_verified: false, ready_for_cutover: blockers.is_empty(), documented, blockers,
        cutover_steps: vec![
            "pause every legacy Frog writer (CLIs, agents) and confirm no legacy lock is active".into(),
            "take a final source snapshot (frog-model-migrate inventory --snapshot NEW)".into(),
            "stage, resume and apply again on that snapshot into a new target".into(),
            "stop frog-model, set FROG_MODEL_DB_PATH to the new target explicitly, start it, verify reads".into(),
            "keep the source snapshot, checkpoint, target and this report for rollback".into(),
        ],
    };
    receipt(&built, &report)?;
    migration::write_snapshot(&built, target)?;
    verify_target(target, &report.tables)?;
    report.target_verified = true;
    Ok(report)
}
