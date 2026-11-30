# Ephor audit hook for Frog events

`frog hook dispatch` supports an `ephor` hook kind that posts Frog's event log to
Ephor's governance-node `/capture` endpoint. It turns coordination events —
claims, locks, task transitions and the rest — into tamper-evident chain entries
without making ordinary Frog writes depend on a remote service.

## Setup

```sh
# The URL must be the full /capture endpoint of the Ephor governance node.
frog hook add http://127.0.0.1:8080/capture --kind ephor

# Explicit dispatch; nothing is sent by ordinary coordination writes.
frog hook dispatch --limit 50
```

Any other kind keeps the original generic batch format
(`{"hook_id", "kind", "events"}`). The `ephor` kind is the only kind that uses
the per-event `/capture` format below.

## Capture body

One HTTP POST is made per event, in `event_log.id` order:

```json
{
  "session_id": "local-client",
  "agent_class": "frog",
  "action": "frog.task.claimed",
  "arguments": [
    "frog_event_id=91",
    "task=example-task",
    "repo=path:482be4c68688a481",
    "summary=claimed example-task"
  ],
  "caller_stack": ["frog.hook.dispatch"]
}
```

| Field | Mapping |
| --- | --- |
| `session_id` | The event's `actor`, or `frog` when no actor was recorded. Bounded to 128 characters. |
| `agent_class` | Always `frog` — the source system, not the human or agent actor. |
| `action` | `frog.<event.kind>`, e.g. `frog.task.dependency_removed`. Bounded to 200 characters. |
| `arguments` | Correlation fields only: Frog event id, task slug, repo path, summary and origin box id. Each is single-line and truncated to 240 characters; at most 8 arguments. |
| `caller_stack` | `["frog.hook.dispatch"]` so the chain records the submitting path. |

The arbitrary `payload_json` of a Frog event is deliberately **not** forwarded:
it can contain URLs, file paths or other material that should not be copied into
an audit intent. The bounded arguments are sufficient to locate the authoritative
row in Frog's own event log.

## Receipts and cursor

A capture is accepted only when the endpoint returns a 2xx status and a JSON body
with `accepted != false` and a non-empty `entry_id`. `entry_id` and `hash` are
returned in the dispatch result under `dispatches[].captures` but are not written
back into Frog's event log; doing so would create new events that the same hook
would try to audit again.

The hook's `last_event_id` advances only through the last successfully captured
event. If event N fails, N and all later events remain eligible for the next
`frog hook dispatch`. A crash after a successful capture but before the cursor
commit can produce a duplicate chain entry; `frog_event_id` in `arguments` makes
that duplicate traceable.

## Failure posture

Hook dispatch is explicit and runs after the Frog write has committed. A failed
capture does not roll the Frog write back; it keeps the cursor and records
`last_status` / `last_error` on the hook. If a deployment requires audit capture
to gate a write, enforce that before the write (for example in the agent proxy or
a local policy gate) rather than relying on this after-the-fact hook.
