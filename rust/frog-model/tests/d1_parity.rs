#![cfg(feature = "sqlite")]
//! contracts/d1-parity.v1.json: what a D1 host needs to reproduce native execution.
//!   schema    the model's final schema as single statements (migrations + idea upgrade),
//!             tables, then indexes, then triggers; plus the rows migrations seed
//!   scenario  requests executed in order natively, with each normalized result
//!   batches   d1::map_plan of every plan in contracts/planner-golden.v2.json
//! Timestamps come from the database clock, so fields ending in `_at` are normalized to
//! "<time>" when set. rust/frog-model/edge (`npm run worker:test`) replays the scenario in
//! a Worker's D1 through the generated planner and must match step by step.
//! Regenerate after review: FROG_D1_PARITY_UPDATE=1 cargo test --features sqlite --test d1_parity
use frog_model::Request;
use rusqlite::{types::ValueRef, Connection};
use serde_json::{json, Map, Value};

const PATH: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/d1-parity.v1.json");

fn database() -> Connection {
    let mut db = Connection::open_in_memory().unwrap();
    db.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
    db.execute_batch(frog_model::MIGRATION).unwrap();
    db.execute_batch(frog_model::SERVICE_MIGRATION).unwrap();
    frog_model::sqlite::upgrade_idea_schema(&mut db, "frog_model_").unwrap();
    db
}

fn schema(db: &Connection) -> Vec<String> {
    let mut out = Vec::new();
    for kind in ["table", "index", "trigger", "view"] {
        let mut st = db.prepare("SELECT sql FROM sqlite_master WHERE type=?1 AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY rowid").unwrap();
        out.extend(st.query_map([kind], |r| r.get::<_, String>(0)).unwrap().map(Result::unwrap));
    }
    out
}

fn sql_value(v: ValueRef) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
        ValueRef::Blob(_) => panic!("no blobs in seed rows"),
    }
}

/// Rows the migrations themselves insert, as parameterized INSERTs.
fn seed(db: &Connection) -> Vec<Value> {
    let tables: Vec<String> = db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid").unwrap()
        .query_map([], |r| r.get(0)).unwrap().map(Result::unwrap).collect();
    let mut out = Vec::new();
    for table in tables {
        let mut st = db.prepare(&format!("SELECT * FROM \"{table}\"")).unwrap();
        let columns: Vec<String> = st.column_names().iter().map(|c| c.to_string()).collect();
        let mut rows = st.query([]).unwrap();
        while let Some(row) = rows.next().unwrap() {
            let params: Vec<Value> = (0..columns.len()).map(|i| sql_value(row.get_ref(i).unwrap())).collect();
            let marks = (1..=columns.len()).map(|i| format!("?{i}")).collect::<Vec<_>>().join(",");
            out.push(json!({"sql": format!("INSERT INTO \"{table}\"({}) VALUES({marks})", columns.join(",")), "params": params}));
        }
    }
    out
}

fn normalize(value: Value) -> Value {
    match value {
        Value::Object(map) => Value::Object(map.into_iter().map(|(k, v)| {
            let v = if (k.ends_with("_at") || k == "expires_at") && !v.is_null() { json!("<time>") } else { normalize(v) };
            (k, v)
        }).collect::<Map<_, _>>()),
        Value::Array(items) => Value::Array(items.into_iter().map(normalize).collect()),
        other => other,
    }
}

/// (actor, command): applied mutations, revision/ownership conflicts, a real takeover, reads.
fn scenario() -> Vec<(&'static str, Value)> {
    vec![
        ("alice", json!({"kind":"register_repo","repo_id":"repo","title":"Repo"})),
        ("alice", json!({"kind":"create_task","repo_id":"repo","task_id":"one","title":"First","priority":1})),
        ("alice", json!({"kind":"create_task","repo_id":"repo","task_id":"two","title":"Second","priority":2,"initial_status":"idea"})),
        ("alice", json!({"kind":"add_dependency","task_id":"one","depends_on":"two"})),
        ("alice", json!({"kind":"board","repo_id":null,"limit":50,"after":null})),
        ("alice", json!({"kind":"describe_task","task_id":"one"})),
        ("alice", json!({"kind":"transition_task","task_id":"two","expected_revision":0,"status":"todo"})),
        ("alice", json!({"kind":"claim_task","task_id":"one","expected_revision":0})),
        ("alice", json!({"kind":"acquire_lock","scope":"repo","lease_id":"lease-1","ttl_seconds":600})),
        ("alice", json!({"kind":"claim_task","task_id":"two","expected_revision":1})),
        ("bob", json!({"kind":"claim_task","task_id":"two","expected_revision":1})),
        ("alice", json!({"kind":"edit_task","task_id":"two","expected_revision":2,"title":"Second, renamed","priority":null})),
        ("alice", json!({"kind":"edit_task_fields","task_id":"two","expected_revision":3,"fields":{"title":null,"priority":0,"repo_id":null,"why":"because","what_text":"this","roi_note":null}})),
        ("alice", json!({"kind":"task_details","task_id":"two"})),
        ("alice", json!({"kind":"record_verification","task_id":"two","expected_revision":4,"target":"verify","passed":true})),
        ("alice", json!({"kind":"verifications","task_id":"two"})),
        ("alice", json!({"kind":"provider_import","source":"github","external_id":"issue-7","repo_id":"repo","task_id":"seven","title":"Imported","priority":2,"status":"todo","expected_revision":null,"why":null,"what_text":"body"})),
        ("alice", json!({"kind":"provider_outbox","source":"github","limit":25,"after":null})),
        ("bob", json!({"kind":"release_lock","scope":"repo","lease_id":"lease-1"})),
        ("alice", json!({"kind":"release_lock","scope":"repo","lease_id":"lease-1"})),
        ("bob", json!({"kind":"acquire_lock","scope":"repo","lease_id":"lease-2","ttl_seconds":600})),
        ("bob", json!({"kind":"take_over_task","task_id":"two","expected_revision":4,"expected_assignee":"alice","lease_id":"lease-2","reason":"stalled"})),
        ("bob", json!({"kind":"task_takeovers","task_id":"two","limit":10,"after":null})),
        ("bob", json!({"kind":"locks","limit":50,"after":null})),
        ("bob", json!({"kind":"release_lock","scope":"repo","lease_id":"lease-2"})),
        ("bob", json!({"kind":"remove_dependency","task_id":"one","depends_on":"two"})),
        ("bob", json!({"kind":"cancel_task","task_id":"seven","expected_revision":0})),
        ("bob", json!({"kind":"repositories","limit":20})),
        ("bob", json!({"kind":"events","after":"0","limit":200})),
        ("bob", json!({"kind":"board","repo_id":"repo","limit":50,"after":null})),
    ]
}

fn build() -> Value {
    let mut db = database();
    let schema = schema(&db);
    let seed = seed(&db);
    db.execute("INSERT INTO frog_model_workspaces VALUES('alpha','Alpha')", []).unwrap();
    let mut steps = Vec::new();
    for (i, (actor, command)) in scenario().into_iter().enumerate() {
        let request: Request = serde_json::from_value(json!({"workspace_id":"alpha","actor":actor,"operation_id":format!("op-{i:02}"),"command":command})).unwrap();
        let result = match frog_model::sqlite::execute(&mut db, request.clone()) {
            Ok(value) => json!({"result": normalize(value)}),
            Err(error) => json!({"error": {"kind": frog_model::error_kind(&request, &error).code(), "message": error}}),
        };
        steps.push(json!({"request": request, "native": result}));
    }
    let golden: Value = serde_json::from_str(include_str!("../../../contracts/planner-golden.v2.json")).unwrap();
    let batches: Vec<Value> = golden["cases"].as_array().unwrap().iter().filter(|c| c.get("plan").is_some()).map(|c| {
        let plan: frog_model::Plan = serde_json::from_value(c["plan"].clone()).unwrap();
        json!({"name": c["name"], "plan": c["plan"], "batch": frog_model::d1::map_plan(&plan).unwrap().to_value()})
    }).collect();
    json!({"contract":"frog.model-d1-parity.v1","workspace":{"sql":"INSERT INTO frog_model_workspaces VALUES('alpha','Alpha')"},
           "schema":schema,"seed":seed,"scenario":steps,"batches":batches})
}

#[test]
fn native_execution_matches_the_d1_parity_contract() {
    let built = serde_json::to_string_pretty(&build()).unwrap() + "\n";
    if std::env::var("FROG_D1_PARITY_UPDATE").as_deref() == Ok("1") {
        std::fs::write(PATH, &built).unwrap();
        return;
    }
    let stored = std::fs::read_to_string(PATH).expect("contracts/d1-parity.v1.json missing; run with FROG_D1_PARITY_UPDATE=1");
    assert!(stored == built, "native execution drifted from contracts/d1-parity.v1.json; review and regenerate");
}

#[test]
fn scenario_exercises_conflicts_and_errors_too() {
    let value = build();
    let steps = value["scenario"].as_array().unwrap();
    assert!(steps.iter().any(|s| s["native"]["result"]["items"].as_array().is_some_and(|i| i.iter().any(|r| r["status"] == "conflict"))), "no conflict step");
    assert!(steps.len() >= 25);
    let takeovers = steps.iter().find(|s| s["request"]["command"]["kind"] == "task_takeovers").unwrap();
    assert_eq!(takeovers["native"]["result"]["items"].as_array().unwrap().len(), 1, "the takeover must really happen");
}
