//! The native planner must reproduce contracts/planner-golden.v1.json exactly; the
//! generated component bindings (edge/) are checked against the same file in Node and
//! in workerd. Regenerate with scripts/planner_golden.py --update after review.
use serde_json::Value;

#[test]
fn native_planner_matches_the_golden_contract() {
    let golden: Value = serde_json::from_str(include_str!("../../../contracts/planner-golden.v1.json")).unwrap();
    assert_eq!(golden["wit"], "frog:model@0.2.0");
    let cases = golden["cases"].as_array().unwrap();
    assert!(cases.len() >= 25);
    for case in cases {
        let request: frog_model::Request = serde_json::from_value(case["request"].clone()).unwrap();
        match frog_model::plan(request) {
            Ok(plan) => assert_eq!(serde_json::to_value(plan).unwrap(), case["plan"], "{}", case["name"]),
            Err(error) => assert_eq!(Value::String(error), case["error"], "{}", case["name"]),
        }
    }
}
