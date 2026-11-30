#!/usr/bin/env python3
"""Golden planner fixtures: every WIT 0.4.0 command plus refusals, with the plan or the
typed error the native planner (`frog-model-plan`) produces. Written to
contracts/planner-golden.v2.json; the Rust test and the generated-bindings checks
(rust/frog-model/edge) must reproduce it exactly. Errors are {kind, message}: the pure
planner only rejects requests, so its kind is always `invalid` (tests/planner_golden.rs
checks that against frog_model::error_kind).

    scripts/planner_golden.py --update   # regenerate from the native planner
    scripts/planner_golden.py --check    # fail if the native planner drifted
"""
import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "contracts/planner-golden.v2.json"
CRATE = ROOT / "rust/frog-model"

COMMANDS = [
    ("register repo", {"kind": "register_repo", "repo_id": "git:abc123", "title": "Frog"}),
    ("create task", {"kind": "create_task", "repo_id": "git:abc123", "task_id": "t-1", "title": "First", "priority": 1}),
    ("create idea", {"kind": "create_task", "repo_id": "git:abc123", "task_id": "t-2", "title": "Idea", "priority": 3, "initial_status": "idea"}),
    ("claim", {"kind": "claim_task", "task_id": "t-1", "expected_revision": 0}),
    ("transition", {"kind": "transition_task", "task_id": "t-1", "expected_revision": 1, "status": "review"}),
    ("cancel", {"kind": "cancel_task", "task_id": "t-2", "expected_revision": 0}),
    ("add dependency", {"kind": "add_dependency", "task_id": "t-1", "depends_on": "t-2"}),
    ("remove dependency", {"kind": "remove_dependency", "task_id": "t-1", "depends_on": "t-2"}),
    ("add conflict", {"kind": "add_conflict", "task_id": "t-2", "conflicts_with": "t-1", "reason": "same files"}),
    ("add conflict, no reason", {"kind": "add_conflict", "task_id": "t-1", "conflicts_with": "t-3", "reason": None}),
    ("remove conflict", {"kind": "remove_conflict", "task_id": "t-3", "conflicts_with": "t-1"}),
    ("describe", {"kind": "describe_task", "task_id": "t-1"}),
    ("board, all", {"kind": "board", "repo_id": None, "limit": 50, "after": None}),
    ("board, invalid cursor", {"kind": "board", "repo_id": "git:abc123", "limit": 10, "after": "t-1"}),
    ("repositories", {"kind": "repositories", "limit": 20}),
    ("events", {"kind": "events", "after": "0", "limit": 100}),
    ("edit", {"kind": "edit_task", "task_id": "t-1", "expected_revision": 2, "title": "Renamed", "priority": None}),
    ("edit fields", {"kind": "edit_task_fields", "task_id": "t-1", "expected_revision": 3,
                     "fields": {"title": None, "priority": 0, "repo_id": None, "why": "because", "what_text": "this", "roi_note": None}}),
    ("details", {"kind": "task_details", "task_id": "t-1"}),
    ("provider import", {"kind": "provider_import", "source": "github", "external_id": "issue-7", "repo_id": "git:abc123", "task_id": "t-7",
                         "title": "Imported", "priority": 2, "status": "todo", "expected_revision": None, "why": None, "what_text": "body"}),
    ("provider outbox", {"kind": "provider_outbox", "source": "github", "limit": 25, "after": None}),
    ("record verification", {"kind": "record_verification", "task_id": "t-1", "expected_revision": 4, "target": "verify", "passed": True}),
    ("verifications", {"kind": "verifications", "task_id": "t-1"}),
    ("acquire lock", {"kind": "acquire_lock", "scope": "git:abc123", "lease_id": "lease-1", "ttl_seconds": 3600}),
    ("release lock", {"kind": "release_lock", "scope": "git:abc123", "lease_id": "lease-1"}),
    ("locks", {"kind": "locks", "limit": 50, "after": None}),
    ("take over", {"kind": "take_over_task", "task_id": "t-1", "expected_revision": 5, "expected_assignee": "agent-a",
                   "lease_id": "lease-2", "reason": "stalled for two days"}),
    ("take over, unassigned", {"kind": "take_over_task", "task_id": "t-1", "expected_revision": 5, "expected_assignee": None,
                               "lease_id": "lease-2", "reason": "pick up"}),
    ("takeover history", {"kind": "task_takeovers", "task_id": "t-1", "limit": 20, "after": None}),
    ("task history", {"kind": "task_history", "task_id": "t-1", "limit": 50, "after": None}),
    ("task history, next page", {"kind": "task_history", "task_id": "t-1", "limit": 50, "after": "50"}),
    # refusals: the same message from both planners
    ("bad id", {"kind": "claim_task", "task_id": "has space", "expected_revision": 0}),
    ("empty title", {"kind": "register_repo", "repo_id": "git:abc123", "title": "  "}),
    ("bad status", {"kind": "transition_task", "task_id": "t-1", "expected_revision": 1, "status": "nope"}),
    ("zero limit", {"kind": "board", "repo_id": None, "limit": 0, "after": None}),
    ("conflict with itself", {"kind": "add_conflict", "task_id": "t-1", "conflicts_with": "t-1", "reason": None}),
    ("bad priority", {"kind": "create_task", "repo_id": "git:abc123", "task_id": "t-9", "title": "x", "priority": 9}),
    ("take over without reason", {"kind": "take_over_task", "task_id": "t-1", "expected_revision": 5, "expected_assignee": None,
                                  "lease_id": "lease-2", "reason": ""}),
    ("takeover history, zero limit", {"kind": "task_takeovers", "task_id": "t-1", "limit": 0, "after": None}),
    ("task history, bad cursor", {"kind": "task_history", "task_id": "t-1", "limit": 10, "after": "later"}),
]


def native(request: dict) -> dict:
    run = subprocess.run(["cargo", "run", "-q", "--offline", "--manifest-path", str(CRATE / "Cargo.toml"), "--bin", "frog-model-plan"],
                         input=json.dumps(request), capture_output=True, text=True)
    if run.returncode == 0:
        return {"plan": json.loads(run.stdout)}
    if run.returncode == 2:
        return {"error": {"kind": "invalid", "message": run.stderr.strip()}}
    raise SystemExit(f"frog-model-plan failed: {run.stderr}")


def build() -> dict:
    cases = []
    for i, (name, command) in enumerate(COMMANDS):
        request = {"workspace_id": "golden", "actor": "fixture", "operation_id": f"op-{i:02d}", "command": command}
        cases.append({"name": name, "request": request, **native(request)})
    return {"contract": "frog.planner-golden.v2", "wit": "frog:model@0.4.0", "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--update", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = json.dumps(build(), indent=2, sort_keys=True) + "\n"
    if args.update:
        OUT.write_text(text)
        print(f"wrote {OUT.relative_to(ROOT)}")
    elif OUT.read_text() != text:
        raise SystemExit(f"{OUT.relative_to(ROOT)} differs from the native planner; review and run --update")
    else:
        print("golden fixtures match the native planner")


if __name__ == "__main__":
    main()
