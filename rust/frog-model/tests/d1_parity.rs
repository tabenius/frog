#![cfg(feature = "sqlite")]
//! contracts/d1-parity.v1.json: what a D1 host needs to reproduce native execution.
//!   schema    the model's final schema as single statements (migrations + idea upgrade),
//!             tables, then indexes, then triggers; plus the rows migrations seed
//!   scenario  requests executed in order natively, with each normalized result
//!   batches   d1::map_plan of every plan in contracts/planner-golden.v2.json
//!   host_checks  a second scenario on a fresh database through the native adapter's
//!             checks outside the plan: exclusive claims (`execute_exclusive_claim`), the
//!             completion fence (`execute_verified_finish`) and the schema version; raw
//!             `sql` steps set up evidence and versions identically on both sides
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
        ("alice", json!({"kind":"create_task","repo_id":"repo","task_id":"three","title":"Third","priority":2,"initial_status":"todo"})),
        ("alice", json!({"kind":"add_conflict","task_id":"three","conflicts_with":"two","reason":"same files"})),
        ("alice", json!({"kind":"add_conflict","task_id":"two","conflicts_with":"three","reason":"again"})),
        ("bob", json!({"kind":"claim_task","task_id":"three","expected_revision":0})),
        ("alice", json!({"kind":"provider_import","source":"github","external_id":"issue-7","repo_id":"repo","task_id":"seven","title":"Imported","priority":2,"status":"todo","expected_revision":null,"why":null,"what_text":"body"})),
        ("alice", json!({"kind":"provider_outbox","source":"github","limit":25,"after":null})),
        ("bob", json!({"kind":"release_lock","scope":"repo","lease_id":"lease-1"})),
        ("alice", json!({"kind":"release_lock","scope":"repo","lease_id":"lease-1"})),
        ("bob", json!({"kind":"acquire_lock","scope":"repo","lease_id":"lease-2","ttl_seconds":600})),
        ("bob", json!({"kind":"take_over_task","task_id":"two","expected_revision":4,"expected_assignee":"alice","lease_id":"lease-2","reason":"stalled"})),
        ("bob", json!({"kind":"task_takeovers","task_id":"two","limit":10,"after":null})),
        ("bob", json!({"kind":"task_history","task_id":"two","limit":10,"after":null})),
        ("bob", json!({"kind":"locks","limit":50,"after":null})),
        ("bob", json!({"kind":"release_lock","scope":"repo","lease_id":"lease-2"})),
        ("bob", json!({"kind":"remove_dependency","task_id":"one","depends_on":"two"})),
        ("bob", json!({"kind":"remove_conflict","task_id":"two","conflicts_with":"three"})),
        ("bob", json!({"kind":"cancel_task","task_id":"seven","expected_revision":0})),
        ("bob", json!({"kind":"repositories","limit":20})),
        ("bob", json!({"kind":"events","after":"0","limit":200})),
        ("bob", json!({"kind":"board","repo_id":"repo","limit":50,"after":null})),
    ]
}

/// Steps for the host checks: ("sql", sql) | (mode, actor, command[, fence]).
fn host_steps() -> Vec<Value> {
    let req = |mode: &str, actor: &str, command: Value| json!({"mode": mode, "actor": actor, "command": command});
    let finish = |lease: &str| json!({"mode": "finish", "actor": "alice",
        "command": {"kind":"transition_task","task_id":"a","expected_revision":3,"status":"done"},
        "fence": {"lease_id": lease, "build_operation": "build-1", "source_identity": "src-1"}});
    let sql = |text: &str| json!({"sql": text});
    vec![
        req("plain", "alice", json!({"kind":"register_repo","repo_id":"repo","title":"Repo"})),
        req("plain", "alice", json!({"kind":"create_task","repo_id":"repo","task_id":"a","title":"A","priority":1,"initial_status":"todo"})),
        req("plain", "alice", json!({"kind":"create_task","repo_id":"repo","task_id":"b","title":"B","priority":1,"initial_status":"todo"})),
        req("plain", "alice", json!({"kind":"acquire_lock","scope":"repo","lease_id":"lease-1","ttl_seconds":600})),
        req("claim", "alice", json!({"kind":"claim_task","task_id":"a","expected_revision":0})),
        // alice holds unparked work: a second claim is refused and changes nothing
        req("claim", "alice", json!({"kind":"claim_task","task_id":"b","expected_revision":0})),
        req("plain", "alice", json!({"kind":"describe_task","task_id":"b"})),
        req("plain", "alice", json!({"kind":"transition_task","task_id":"a","expected_revision":1,"status":"review"})),
        req("plain", "alice", json!({"kind":"transition_task","task_id":"a","expected_revision":2,"status":"published"})),
        finish("lease-1"),  // no runner evidence yet
        sql("INSERT INTO frog_model_build_runs VALUES('alpha','build-1','a','verify',(SELECT revision FROM frog_model_tasks WHERE workspace_id='alpha' AND task_id='a'),'{\"source_identity\":\"src-1\",\"items\":[{\"passed\":1}]}')"),
        sql("INSERT INTO frog_model_verifications(workspace_id,task_id,revision,passed,target,checked_at) VALUES('alpha','a',(SELECT revision FROM frog_model_tasks WHERE workspace_id='alpha' AND task_id='a'),1,'verify','2000-01-01T00:00:00.000Z')"),
        finish("lease-1"),  // evidence, but the verification is stale
        sql("UPDATE frog_model_verifications SET checked_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE workspace_id='alpha' AND task_id='a'"),
        finish("lease-wrong"),  // not the live lease
        finish("lease-1"),  // completes and releases the lease
        req("plain", "alice", json!({"kind":"locks","limit":50,"after":null})),
        req("plain", "alice", json!({"kind":"describe_task","task_id":"a"})),
        // the live table is CHECK(version=2); recreate it to simulate other schema versions
        sql("DROP TABLE frog_model_schema; CREATE TABLE frog_model_schema(version INTEGER NOT NULL); INSERT INTO frog_model_schema VALUES(3)"),
        req("plain", "alice", json!({"kind":"repositories","limit":20})),
        sql("DROP TABLE frog_model_schema; CREATE TABLE frog_model_schema(version INTEGER NOT NULL); INSERT INTO frog_model_schema VALUES(1)"),
        req("plain", "alice", json!({"kind":"create_task","repo_id":"repo","task_id":"c","title":"C","priority":2,"initial_status":"idea"})),
        req("plain", "alice", json!({"kind":"create_task","repo_id":"repo","task_id":"c","title":"C","priority":2,"initial_status":"todo"})),
        sql("DROP TABLE frog_model_schema; CREATE TABLE frog_model_schema(version INTEGER NOT NULL); INSERT INTO frog_model_schema VALUES(2)"),
        req("plain", "alice", json!({"kind":"board","repo_id":null,"limit":50,"after":null})),
    ]
}

fn host_checks() -> Vec<Value> {
    let mut db = database();
    db.execute("INSERT INTO frog_model_workspaces VALUES('alpha','Alpha')", []).unwrap();
    host_steps().into_iter().enumerate().map(|(i, step)| {
        if let Some(sql) = step["sql"].as_str() {
            db.execute_batch(sql).unwrap();
            return step;
        }
        let request: Request = serde_json::from_value(json!({"workspace_id":"alpha","actor":step["actor"],"operation_id":format!("host-{i:02}"),"command":step["command"]})).unwrap();
        let outcome = match step["mode"].as_str().unwrap() {
            "claim" => frog_model::sqlite::execute_exclusive_claim(&mut db, request.clone(), "frog_model_"),
            "finish" => {
                let f = &step["fence"];
                frog_model::sqlite::execute_verified_finish(&mut db, request.clone(), "frog_model_", frog_model::sqlite::FinishFence {
                    lease_id: f["lease_id"].as_str().unwrap(), build_operation: f["build_operation"].as_str().unwrap(), source_identity: f["source_identity"].as_str().unwrap() })
            }
            _ => frog_model::sqlite::execute(&mut db, request.clone()),
        };
        let native = match outcome {
            Ok(value) => json!({"result": normalize(value)}),
            Err(error) => json!({"error": {"kind": frog_model::error_kind(&request, &error).code(), "message": error}}),
        };
        let mut out = json!({"mode": step["mode"], "request": request, "native": native});
        if !step["fence"].is_null() { out["fence"] = step["fence"].clone(); }
        out
    }).collect()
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
           "schema":schema,"seed":seed,"scenario":steps,"batches":batches,"host_checks":host_checks()})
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
    let host = value["host_checks"].as_array().unwrap();
    let messages: Vec<&str> = host.iter().filter_map(|s| s["native"]["error"]["message"].as_str()).collect();
    for expected in ["explicit pause or handoff of current work is required", "completion requires current runner evidence and exact live lease",
                     "completion verification expired", "unsupported model schema", "idea requires explicit model schema v2 upgrade"] {
        assert!(messages.contains(&expected), "host checks never produce: {expected}");
    }
    let done = host.iter().filter(|s| s["mode"] == "finish").filter_map(|s| s["native"]["result"]["items"][0]["status"].as_str()).collect::<Vec<_>>();
    assert_eq!(done, ["applied"], "exactly one finish must succeed");
}
