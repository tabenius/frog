//! The native planner must reproduce contracts/planner-golden.v2.json exactly, including
//! each error's kind; the generated component bindings (edge/) are checked against the
//! same file in Node and in workerd. Regenerate with scripts/planner_golden.py --update.
use serde_json::Value;

#[test]
fn native_planner_matches_the_golden_contract() {
    let golden: Value = serde_json::from_str(include_str!("../../../contracts/planner-golden.v2.json")).unwrap();
    assert_eq!(golden["wit"], "frog:model@0.3.0");
    let cases = golden["cases"].as_array().unwrap();
    assert!(cases.len() >= 30);
    for case in cases {
        let request: frog_model::Request = serde_json::from_value(case["request"].clone()).unwrap();
        match frog_model::plan(request.clone()) {
            Ok(plan) => assert_eq!(serde_json::to_value(plan).unwrap(), case["plan"], "{}", case["name"]),
            Err(error) => {
                assert_eq!(Value::String(error.clone()), case["error"]["message"], "{}", case["name"]);
                assert_eq!(frog_model::error_kind(&request, &error).code(), case["error"]["kind"], "{}", case["name"]);
            }
        }
    }
}

#[test]
fn every_wit_command_has_a_golden_case() {
    let wit = include_str!("../wit/model.wit");
    let golden = include_str!("../../../contracts/planner-golden.v2.json");
    let start = wit.find("variant command {").unwrap() + "variant command {".len();
    let variant = &wit[start..start + wit[start..].find('}').unwrap()];
    let cases: Vec<&str> = variant.split(',').filter_map(|c| c.trim().split('(').next()).filter(|c| !c.is_empty()).collect();
    assert_eq!(cases.len(), 23, "{cases:?}");
    for case in cases {
        let kind = format!("\"kind\": \"{}\"", case.replace('-', "_"));
        assert!(golden.contains(&kind), "no golden case for WIT command {case}");
    }
}
