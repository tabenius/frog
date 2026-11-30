import json
import unittest

from _util import fresh_db
from ragbaz_frog import main_cli, store


class EventHooks(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(fresh_db())

    def tearDown(self):
        self.conn.close()

    def test_add_list_remove_hook(self):
        added = store.event_hook_add(self.conn, "https://example.test/frog", kind="slack")
        self.assertTrue(added["ok"], added)
        hooks = store.event_hook_list(self.conn)["hooks"]
        self.assertEqual(len(hooks), 1)
        self.assertEqual(hooks[0]["kind"], "slack")
        removed = store.event_hook_remove(self.conn, hooks[0]["id"])
        self.assertTrue(removed["ok"], removed)
        self.assertEqual(store.event_hook_list(self.conn)["hooks"], [])

    def test_dispatch_posts_new_events_and_advances_cursor(self):
        added = store.event_hook_add(self.conn, "https://example.test/frog")
        hook_id = added["hook"]["id"]
        store.record_event(self.conn, kind="task.claimed", summary="claimed x")
        self.conn.commit()
        calls = []

        def fake(url, body):
            calls.append((url, body))
            return 204, ""

        result = store.event_hook_dispatch(self.conn, request_fn=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls[0][0], "https://example.test/frog")
        self.assertGreaterEqual(len(calls[0][1]["events"]), 1)
        hook = store.event_hook_list(self.conn)["hooks"][0]
        self.assertGreaterEqual(hook["last_event_id"], calls[0][1]["events"][-1]["id"])
        empty = store.event_hook_dispatch(self.conn, hook_id=hook_id, request_fn=fake)
        self.assertTrue(empty["ok"], empty)
        self.assertEqual(empty["dispatches"][0]["sent"], 0)

    def test_dispatch_failure_keeps_cursor_and_records_error(self):
        added = store.event_hook_add(self.conn, "https://example.test/frog")
        hook_id = added["hook"]["id"]
        store.record_event(self.conn, kind="task.claimed", summary="claimed x")
        self.conn.commit()

        def fail(url, body):
            return 500, "nope"

        result = store.event_hook_dispatch(self.conn, hook_id=hook_id, request_fn=fail)
        self.assertFalse(result["ok"])
        hook = store.event_hook_list(self.conn)["hooks"][0]
        self.assertEqual(hook["last_event_id"], 0)
        self.assertEqual(hook["last_status"], 500)
        self.assertEqual(hook["last_error"], "nope")

    def _reset_cursor_to_hook_add(self, hook_id):
        row = self.conn.execute(
            "SELECT id FROM event_log WHERE kind = 'hook.added' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.conn.execute(
            "UPDATE event_hooks SET last_event_id = ? WHERE id = ?",
            (row["id"], hook_id),
        )
        self.conn.commit()

    def test_cli_accepts_ephor_hook_kind(self):
        args = main_cli.build_parser().parse_args(
            ["hook", "add", "http://example.test/capture", "--kind", "ephor"]
        )
        self.assertEqual(args.kind, "ephor")

    def test_ephor_body_maps_actor_action_and_bounded_arguments(self):
        body = store._ephor_capture_body({
            "id": 7,
            "kind": "task.claimed",
            "actor": "claude",
            "task_slug": "example-task",
            "summary": "claimed\nexample-task",
            "payload": {"secret": "do-not-forward"},
        })
        self.assertEqual(body["session_id"], "claude")
        self.assertEqual(body["agent_class"], "frog")
        self.assertEqual(body["action"], "frog.task.claimed")
        self.assertEqual(body["caller_stack"], ["frog.hook.dispatch"])
        joined = json.dumps(body)
        self.assertIn("frog_event_id=7", joined)
        self.assertIn("task=example-task", joined)
        self.assertIn("summary=claimed example-task", joined)
        self.assertNotIn("do-not-forward", joined)
        fallback = store._ephor_capture_body({"id": 8, "kind": "task.finished"})
        self.assertEqual(fallback["session_id"], "frog")

    def test_ephor_dispatch_posts_each_event_and_advances_cursor(self):
        added = store.event_hook_add(
            self.conn, "https://example.test/capture", kind="ephor"
        )
        hook_id = added["hook"]["id"]
        self._reset_cursor_to_hook_add(hook_id)
        store.record_event(
            self.conn, kind="task.claimed", actor="claude", summary="claimed x"
        )
        store.record_event(
            self.conn, kind="task.finished", actor="codex", summary="finished x"
        )
        self.conn.commit()
        calls = []

        def fake(url, body):
            calls.append((url, body))
            return 200, json.dumps({
                "entry_id": f"entry-{len(calls)}", "hash": "h", "accepted": True
            })

        result = store.event_hook_dispatch(self.conn, hook_id=hook_id, request_fn=fake)
        self.assertTrue(result["ok"], result)
        dispatch = result["dispatches"][0]
        self.assertEqual(dispatch["sent"], 2)
        self.assertEqual(
            [body["action"] for _, body in calls],
            ["frog.task.claimed", "frog.task.finished"],
        )
        self.assertEqual(
            [capture["entry_id"] for capture in dispatch["captures"]],
            ["entry-1", "entry-2"],
        )
        hook = store.event_hook_list(self.conn)["hooks"][0]
        self.assertEqual(hook["last_event_id"], dispatch["captures"][-1]["event_id"])
        empty = store.event_hook_dispatch(
            self.conn, hook_id=hook_id, request_fn=fake
        )
        self.assertTrue(empty["ok"], empty)
        self.assertEqual(empty["dispatches"][0]["sent"], 0)
        self.assertEqual(len(calls), 2)

    def test_ephor_dispatch_partial_failure_keeps_cursor_at_last_success(self):
        added = store.event_hook_add(
            self.conn, "https://example.test/capture", kind="ephor"
        )
        hook_id = added["hook"]["id"]
        self._reset_cursor_to_hook_add(hook_id)
        store.record_event(
            self.conn, kind="task.first", actor="claude", summary="first"
        )
        store.record_event(
            self.conn, kind="task.second", actor="claude", summary="second"
        )
        self.conn.commit()
        first_id = self.conn.execute(
            "SELECT id FROM event_log WHERE kind = 'task.first'"
        ).fetchone()["id"]

        def partial(url, body):
            if body["action"] == "frog.task.first":
                return 200, json.dumps({"entry_id": "e1", "hash": "h", "accepted": True})
            return 200, json.dumps({"entry_id": "", "hash": "", "accepted": True})

        result = store.event_hook_dispatch(
            self.conn, hook_id=hook_id, request_fn=partial
        )
        self.assertFalse(result["ok"], result)
        dispatch = result["dispatches"][0]
        self.assertEqual(dispatch["sent"], 1)
        self.assertEqual(dispatch["attempted"], 2)
        self.assertEqual(dispatch["error"], "incomplete Ephor capture receipt")
        hook = store.event_hook_list(self.conn)["hooks"][0]
        self.assertEqual(hook["last_event_id"], first_id)

        retry_calls = []

        def retry(url, body):
            retry_calls.append(body)
            return 200, json.dumps({"entry_id": "e2", "hash": "h2", "accepted": True})

        again = store.event_hook_dispatch(
            self.conn, hook_id=hook_id, request_fn=retry
        )
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["dispatches"][0]["sent"], 1)
        self.assertEqual([body["action"] for body in retry_calls], ["frog.task.second"])

    def test_digest_markdown_contains_recent_events(self):
        store.record_event(self.conn, kind="task.finished", summary="finished x", actor="codex")
        self.conn.commit()
        digest = store.event_digest_markdown(self.conn, limit=5)
        self.assertTrue(digest["ok"], digest)
        self.assertIn("# frog event digest", digest["markdown"])
        self.assertIn("task.finished", digest["markdown"])
        self.assertIn("finished x", digest["markdown"])


if __name__ == "__main__":
    unittest.main()
