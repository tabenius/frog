"""The model client reports the server's classified errors with their reason."""
import unittest
from unittest.mock import patch

from ragbaz_frog import model_client

RESULT = {"schema": model_client.RESULT_SCHEMA, "items": []}


def reply(status, payload):
    return patch.object(model_client.ModelClient, "_request", return_value=(status, payload))


class ErrorReasonTests(unittest.TestCase):
    def setUp(self):
        self.client = model_client.ModelClient("http://localhost:9091/")

    def write(self):
        return self.client.write("local", "op", {"kind": "claim_task", "task_id": "t", "expected_revision": 0})

    def test_refusals_carry_their_reason(self):
        with reply(409, {"error": "explicit pause or handoff of current work is required", "code": "refused",
                         "reason": "explicit pause or handoff of current work is required"}):
            with self.assertRaises(model_client.ModelError) as e:
                self.write()
        self.assertEqual((e.exception.code, str(e.exception), e.exception.status),
                         ("refused", "explicit pause or handoff of current work is required", 409))

    def test_invalid_requests_and_storage_failures(self):
        with reply(400, {"error": "invalid title", "code": "invalid", "reason": "invalid title"}):
            with self.assertRaises(model_client.ModelError) as e:
                self.write()
        self.assertEqual((e.exception.code, str(e.exception)), ("invalid_request", "invalid title"))
        with reply(503, {"error": "storage operation failed", "code": "storage", "reason": "atomic operation failed (database is locked)"}):
            with self.assertRaises(model_client.ModelError) as e:
                self.client.read("local", "board", {})
        self.assertEqual((e.exception.code, str(e.exception)), ("unavailable", "storage operation failed: atomic operation failed (database is locked)"))

    def test_unsupported_data_formats(self):
        reason = "unsupported data format 20200101-1; explicit migration to 20261020-3 required"
        with reply(409, {"error": reason, "code": "unsupported-format", "reason": reason}):
            with self.assertRaises(model_client.ModelError) as e:
                self.write()
        self.assertEqual((e.exception.code, str(e.exception)), ("unsupported_format", reason))

    def test_an_unchanged_operation_names_the_likely_causes(self):
        with reply(409, {**RESULT, "items": [{"status": "conflict"}]}):
            with self.assertRaises(model_client.ModelError) as e:
                self.write()
        self.assertEqual(e.exception.code, "conflict")
        self.assertIn("unknown repository or task id (use the id, not a name)", str(e.exception))

    def test_older_servers_without_a_code_behave_as_before(self):
        with reply(503, {"error": "storage operation failed"}):
            with self.assertRaises(model_client.ModelError) as e:
                self.write()
        self.assertEqual((e.exception.code, str(e.exception)), ("unavailable", "storage operation failed"))


if __name__ == "__main__":
    unittest.main()
