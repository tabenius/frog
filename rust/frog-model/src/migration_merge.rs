//! Merge import: legacy Frog data added to an existing, live model workspace.
//!
//! The live model stays authoritative for everything it already has (owner policy,
//! 2026-11-30): a task, repository or dependency edge between existing tasks is never
//! changed. Added from the verified legacy checkpoint:
//!   - repositories and tasks the live model does not have (with details, provider identity
//!     unless that identity is already used by a live task, and their seed receipts),
//!   - dependency edges that involve an added task,
//!   - conflicts and task history (the live model has never held legacy ones).
//! Differences on tasks both sides have are reported for review, never applied.
//!
//! `merge` reads the live database read-only (a consistent copy), re-verifies the legacy
//! checkpoint against the reviewed source, merges in memory, proves that every
//! pre-existing row is unchanged and that exactly the planned rows were added, then
//! writes a NEW database exclusively. Switching the server to it is the cutover step.
use crate::{migration, migration_apply, migration_checkpoint, migration_projection::Finding};
use rusqlite::{types::{Value, ValueRef}, Connection};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

pub const DATA_FORMAT: &str = "20261130-6";
const SCHEMA: &str = "frog.migration-merge.v1";

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Difference {
    pub task_id: String,
    pub field: String,
    /// Values for status/assignee/priority/repository; titles are only flagged.
    pub live: Option<String>,
    pub legacy: Option<String>,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Merged {
    pub schema: String,
    pub data_format_version: crate::data_format::DataFormatVersion,
    pub workspace_id: String,
    pub source_sha256: String,
    pub checkpoint_logical_sha256: String,
    /// Rows added per table.
    pub added: BTreeMap<String, u64>,
    /// Legacy rows deliberately not added, by reason.
    pub kept_live: BTreeMap<String, u64>,
    /// Tasks both sides have, where legacy differs (live kept).
    pub differences: Vec<Difference>,
    pub live_rows_unchanged: bool,
    pub target_verified: bool,
    pub documented: Vec<Finding>,
    pub blockers: Vec<Finding>,
    pub ready_for_cutover: bool,
}

fn error(error: rusqlite::Error) -> String {
    format!("migration merge failed: {error}")
}

fn columns(db: &Connection, table: &str) -> Result<Vec<String>, String> {
    db.prepare("SELECT name FROM pragma_table_info(?1) ORDER BY cid").map_err(error)?
        .query_map([table], |r| r.get(0)).map_err(error)?.collect::<Result<_, _>>().map_err(error)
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

/// Every row of `table` as (digest → count): a multiset, to prove what changed.
fn row_digests(db: &Connection, table: &str) -> Result<BTreeMap<String, u64>, String> {
    let cols = columns(db, table)?;
    let list = cols.iter().map(|c| format!("\"{c}\"")).collect::<Vec<_>>().join(",");
    let mut statement = db.prepare(&format!("SELECT {list} FROM \"{table}\"")).map_err(error)?;
    let mut rows = statement.query([]).map_err(error)?;
    let mut out = BTreeMap::new();
    while let Some(row) = rows.next().map_err(error)? {
        let values: Vec<_> = (0..cols.len()).map(|i| row.get_ref(i).map(cell)).collect::<Result<_, _>>().map_err(error)?;
        let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(&(&cols, values)).map_err(|e| e.to_string())?));
        *out.entry(digest).or_insert(0) += 1;
    }
    Ok(out)
}

fn model_tables(db: &Connection) -> Result<Vec<String>, String> {
    db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'frog\\_model\\_%' ESCAPE '\\' ORDER BY name").map_err(error)?
        .query_map([], |r| r.get(0)).map_err(error)?.collect::<Result<_, _>>().map_err(error)
}

/// Rows of `table` in `from` selected by `filter` (a WHERE clause), as value vectors.
fn rows(from: &Connection, table: &str, cols: &[String], filter: &str) -> Result<Vec<Vec<Value>>, String> {
    let list = cols.iter().map(|c| format!("\"{c}\"")).collect::<Vec<_>>().join(",");
    let mut statement = from.prepare(&format!("SELECT {list} FROM \"{table}\" WHERE {filter}")).map_err(error)?;
    let mut query = statement.query([]).map_err(error)?;
    let mut out = Vec::new();
    while let Some(row) = query.next().map_err(error)? {
        out.push((0..cols.len()).map(|i| row.get(i)).collect::<Result<_, _>>().map_err(error)?);
    }
    Ok(out)
}

fn ids(db: &Connection, sql: &str) -> Result<BTreeSet<String>, String> {
    db.prepare(sql).map_err(error)?.query_map([], |r| r.get(0)).map_err(error)?.collect::<Result<_, _>>().map_err(error)
}

fn quote(id: &str) -> String {
    format!("'{}'", id.replace('\'', "''"))
}

fn in_list(values: &BTreeSet<String>) -> String {
    if values.is_empty() { "(NULL)".into() } else { format!("({})", values.iter().map(|v| quote(v)).collect::<Vec<_>>().join(",")) }
}

pub fn merge(source: &Path, workspace: &str, checkpoint: &Path, into: &Path, target: &Path) -> Result<Merged, String> {
    let verified = migration_checkpoint::resume(source, workspace, checkpoint)?;
    let staged = migration::capture(checkpoint)?;
    let live = migration::capture(into)?;
    // The live copy, brought to the server's current additive schema (as a start would).
    let bytes = live.serialize("main").map_err(error)?;
    let mut db = Connection::open_in_memory().map_err(error)?;
    db.deserialize_read_exact("main", &mut std::io::Cursor::new(bytes.to_vec()), bytes.len(), false).map_err(error)?;
    db.execute_batch("PRAGMA foreign_keys=ON;").map_err(error)?;
    db.execute_batch(crate::SERVICE_MIGRATION).map_err(error)?;
    let version: i64 = db.query_row("SELECT version FROM frog_model_schema", [], |r| r.get(0)).map_err(error)?;
    if version != 2 { return Err("the live model must be at schema v2".into()); }
    let ws = quote(workspace);
    let present: bool = db.query_row(&format!("SELECT EXISTS(SELECT 1 FROM frog_model_workspaces WHERE workspace_id={ws})"), [], |r| r.get(0)).map_err(error)?;
    if !present { return Err(format!("live model has no workspace {workspace}")); }
    let history_rows: i64 = db.query_row(&format!("SELECT count(*) FROM frog_model_task_history WHERE workspace_id={ws}"), [], |r| r.get(0)).map_err(error)?;
    if history_rows != 0 { return Err("live workspace already holds imported history: merge once".into()); }

    let before: BTreeMap<String, BTreeMap<String, u64>> = model_tables(&db)?.into_iter()
        .map(|t| row_digests(&db, &t).map(|d| (t, d))).collect::<Result<_, _>>()?;

    let live_repos = ids(&db, &format!("SELECT repo_id FROM frog_model_repos WHERE workspace_id={ws}"))?;
    let live_tasks = ids(&db, &format!("SELECT task_id FROM frog_model_tasks WHERE workspace_id={ws}"))?;
    let staged_repos = ids(&staged, &format!("SELECT repo_id FROM frog_model_repos WHERE workspace_id={ws}"))?;
    let staged_tasks = ids(&staged, &format!("SELECT task_id FROM frog_model_tasks WHERE workspace_id={ws}"))?;
    let new_repos: BTreeSet<String> = staged_repos.difference(&live_repos).cloned().collect();
    let new_tasks: BTreeSet<String> = staged_tasks.difference(&live_tasks).cloned().collect();
    let used_providers = ids(&db, &format!("SELECT source||char(31)||external_id FROM frog_model_provider_items WHERE workspace_id={ws}"))?;

    // Differences on tasks both sides have (live kept).
    let mut differences = Vec::new();
    let compare = "SELECT task_id,status,assignee,CAST(priority AS TEXT),repo_id,title FROM frog_model_tasks WHERE workspace_id=";
    let read = |c: &Connection| -> Result<BTreeMap<String, Vec<Option<String>>>, String> {
        let mut st = c.prepare(&format!("{compare}{ws}")).map_err(error)?;
        let mut q = st.query([]).map_err(error)?;
        let mut m = BTreeMap::new();
        while let Some(r) = q.next().map_err(error)? {
            m.insert(r.get::<_, String>(0).map_err(error)?, (1..6).map(|i| r.get::<_, Option<String>>(i)).collect::<Result<_, _>>().map_err(error)?);
        }
        Ok(m)
    };
    let (live_view, staged_view) = (read(&db)?, read(&staged)?);
    for (task, legacy) in &staged_view {
        if let Some(current) = live_view.get(task) {
            for (i, field) in ["status", "assignee", "priority", "repository", "title"].iter().enumerate() {
                if current[i] != legacy[i] {
                    let (l, g) = if *field == "title" { (None, None) } else { (current[i].clone(), legacy[i].clone()) };
                    differences.push(Difference { task_id: task.clone(), field: (*field).into(), live: l, legacy: g });
                }
            }
        }
    }

    let mut added: BTreeMap<String, u64> = BTreeMap::new();
    let mut kept_live: BTreeMap<String, u64> = BTreeMap::new();
    let mut planned: BTreeMap<String, BTreeMap<String, u64>> = BTreeMap::new();
    db.execute_batch("PRAGMA foreign_keys=OFF;").map_err(error)?;  // insert order vs. FKs; checked below
    let tx = db.transaction().map_err(error)?;
    let mut insert = |table: &str, cols: &[String], values: Vec<Vec<Value>>| -> Result<(), String> {
        let list = cols.iter().map(|c| format!("\"{c}\"")).collect::<Vec<_>>().join(",");
        let marks = (1..=cols.len()).map(|i| format!("?{i}")).collect::<Vec<_>>().join(",");
        for row in values {
            tx.execute(&format!("INSERT INTO \"{table}\"({list}) VALUES({marks})"), rusqlite::params_from_iter(row)).map_err(error)?;
            *added.entry(table.into()).or_insert(0) += 1;
        }
        Ok(())
    };
    let tasks_in = in_list(&new_tasks);
    let repos_in = in_list(&new_repos);
    // Seed receipts referenced by added repositories and tasks.
    let ops = ids(&staged, &format!("SELECT last_operation_id FROM frog_model_repos WHERE workspace_id={ws} AND repo_id IN {repos_in}
        UNION SELECT last_operation_id FROM frog_model_tasks WHERE workspace_id={ws} AND task_id IN {tasks_in}"))?;
    let plan: Vec<(&str, String)> = vec![
        ("frog_model_operations", format!("workspace_id={ws} AND operation_id IN {}", in_list(&ops))),
        ("frog_model_repos", format!("workspace_id={ws} AND repo_id IN {repos_in}")),
        ("frog_model_tasks", format!("workspace_id={ws} AND task_id IN {tasks_in}")),
        ("frog_model_task_details", format!("workspace_id={ws} AND task_id IN {tasks_in}")),
        ("frog_model_dependencies", format!("workspace_id={ws} AND (task_id IN {tasks_in} OR depends_on IN {tasks_in})")),
        ("frog_model_conflicts", format!("workspace_id={ws}")),
        ("frog_model_task_history", format!("workspace_id={ws}")),
    ];
    for (table, filter) in &plan {
        let cols = columns(&tx, table)?;
        if columns(&staged, table)? != cols { return Err(format!("checkpoint table {table} does not have the server's columns")); }
        let values = rows(&staged, table, &cols, filter)?;
        let values: Vec<Vec<Value>> = if *table == "frog_model_conflicts" {
            // Skip pairs the live model already has (it may have gained conflicts after an upgrade).
            let existing = ids(&tx, &format!("SELECT task_id||char(31)||conflicts_with FROM frog_model_conflicts WHERE workspace_id={ws}"))?;
            values.into_iter().filter(|v| match (&v[1], &v[2]) {
                (Value::Text(a), Value::Text(b)) => { let keep = !existing.contains(&format!("{a}\u{1f}{b}")); if !keep { *kept_live.entry("conflict_already_present".into()).or_insert(0) += 1; } keep }
                _ => true,
            }).collect()
        } else { values };
        for row in &values {
            let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(&(&cols, row.iter().map(|v| cell(ValueRef::from(v))).collect::<Vec<_>>())).map_err(|e| e.to_string())?));
            *planned.entry((*table).into()).or_default().entry(digest).or_insert(0) += 1;
        }
        insert(table, &cols, values)?;
    }
    // Provider identities: only for added tasks, and never one a live task already uses.
    let cols = columns(&tx, "frog_model_provider_items")?;
    let mut providers = Vec::new();
    for row in rows(&staged, "frog_model_provider_items", &cols, &format!("workspace_id={ws} AND task_id IN {tasks_in}"))? {
        let key = match (&row[1], &row[2]) { (Value::Text(s), Value::Text(e)) => format!("{s}\u{1f}{e}"), _ => String::new() };
        if used_providers.contains(&key) { *kept_live.entry("provider_identity_in_use".into()).or_insert(0) += 1; continue; }
        let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(&(&cols, row.iter().map(|v| cell(ValueRef::from(v))).collect::<Vec<_>>())).map_err(|e| e.to_string())?));
        *planned.entry("frog_model_provider_items".into()).or_default().entry(digest).or_insert(0) += 1;
        providers.push(row);
    }
    insert("frog_model_provider_items", &cols, providers)?;
    let live_edges: i64 = staged.query_row(&format!("SELECT count(*) FROM frog_model_dependencies WHERE workspace_id={ws} AND task_id NOT IN {tasks_in} AND depends_on NOT IN {tasks_in}"), [], |r| r.get(0)).map_err(error)?;
    if live_edges > 0 { kept_live.insert("dependency_between_live_tasks".into(), live_edges as u64); }
    kept_live.insert("task_already_live".into(), (staged_tasks.len() - new_tasks.len()) as u64);
    kept_live.insert("repository_already_live".into(), (staged_repos.len() - new_repos.len()) as u64);
    let violations = tx.prepare("PRAGMA foreign_key_check").map_err(error)?.query_map([], |_| Ok(())).map_err(error)?.count();
    if violations != 0 { return Err("merged model has foreign-key violations".into()); }
    tx.execute_batch("CREATE TABLE frog_migration_merged(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema TEXT NOT NULL, data_format_version TEXT NOT NULL,
        workspace_id TEXT NOT NULL, source_sha256 TEXT NOT NULL, checkpoint_logical_sha256 TEXT NOT NULL,
        merged_at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))) STRICT;").map_err(error)?;
    tx.execute("INSERT INTO frog_migration_merged(singleton,schema,data_format_version,workspace_id,source_sha256,checkpoint_logical_sha256) VALUES(1,?1,?2,?3,?4,?5)",
        rusqlite::params![SCHEMA, DATA_FORMAT, workspace, verified.projection.preservation.snapshot_sha256, verified.checkpoint_logical_sha256]).map_err(error)?;
    tx.commit().map_err(error)?;
    db.execute_batch("PRAGMA foreign_keys=ON;").map_err(error)?;

    // Proof: after = before + exactly the planned rows, table by table.
    let mut unchanged = true;
    for table in model_tables(&db)? {
        let after = row_digests(&db, &table)?;
        let mut expected = before.get(&table).cloned().unwrap_or_default();
        for (digest, n) in planned.get(&table).cloned().unwrap_or_default() { *expected.entry(digest).or_insert(0) += n; }
        if after != expected { unchanged = false; }
    }
    if !unchanged { return Err("merge changed pre-existing live rows or added unplanned rows".into()); }
    let integrity: String = db.query_row("PRAGMA integrity_check", [], |r| r.get(0)).map_err(error)?;
    if integrity != "ok" { return Err("merged model failed the integrity check".into()); }

    let (documented, blockers): (Vec<Finding>, Vec<Finding>) = verified.projection.model.findings.iter()
        .filter(|f| f.count > 0).cloned()
        .partition(|f| migration_apply::DOCUMENTED_RULES.contains(&f.code.as_str()));
    let mut report = Merged {
        schema: SCHEMA.into(), data_format_version: DATA_FORMAT.parse()?, workspace_id: workspace.into(),
        source_sha256: verified.projection.preservation.snapshot_sha256.clone(),
        checkpoint_logical_sha256: verified.checkpoint_logical_sha256.clone(),
        added, kept_live, differences, live_rows_unchanged: true, target_verified: false,
        ready_for_cutover: blockers.is_empty(), documented, blockers,
    };
    migration::write_snapshot(&db, target)?;
    // The written file must hold exactly what was verified in memory.
    let written = migration::capture(target)?;
    for table in model_tables(&db)? {
        if row_digests(&written, &table)? != row_digests(&db, &table)? { return Err(format!("written target table {table} differs")); }
    }
    report.target_verified = true;
    Ok(report)
}
