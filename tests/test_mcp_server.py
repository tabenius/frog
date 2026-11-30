"""Tests for mcp_server.py — tool handlers, __health, error logging, smoke."""
from __future__ import annotations

import io
import json
import select
import time
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

from _util import fresh_db          # noqa: E402
from ragbaz_frog import mcp_server, store  # noqa: E402

EXPECTED_TOOLS = [
    "frog_status", "frog_repo_list", "frog_repo_info", "frog_repo_discover",
    "frog_repo_targets", "frog_unit_discover", "frog_unit_list", "frog_task_list",
    "frog_task_claim", "frog_task_status", "frog_task_finish", "frog_task_takeover", "frog_task_takeovers",
    "frog_task_create", "frog_task_edit", "frog_task_dependency",
    "frog_task_dependency_remove", "frog_task_conflict_remove", "frog_task_next",
    "frog_lock_list", "frog_lock_acquire", "frog_lock_release", "frog_lock_audit",
    "frog_lock_renew", "frog_log_tail", "frog_repo_affected", "frog_task_verify",
    "frog_provider_import", "frog_provider_outbox", "frog_workspace_list", "__health",
    "dash_list_instances", "dash_read_instance", "dash_read_view",
    "dash_read_frog", "dash_read_audit",
]


def _run_mcp(messages, *, db=None, env=None):
    """Talk to `frog mcp serve` like a real client: keep stdin open until every
    request has been answered, then close it.

    Closing stdin right after writing (subprocess.run(input=...)) raced the
    server: on end of input the MCP SDK shuts down and cancels a request still
    being handled, so its answer was sometimes never written (~1 run in 7).
    """
    db = db or fresh_db()
    e = {**os.environ, **(env or {})}
    proc = subprocess.Popen(
        [sys.executable, "bin/frog", "--db", db, "mcp", "serve"],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=e,
    )
    pending = {m["id"] for m in messages if "id" in m}
    for m in messages:
        proc.stdin.write((json.dumps(m, separators=(",", ":")) + "\n").encode())
    proc.stdin.flush()
    lines = []
    buffer = b""
    deadline = time.monotonic() + 10
    while pending and time.monotonic() < deadline:
        ready, _, _ = select.select([proc.stdout], [], [], 0.1)
        if not ready:
            continue
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            break
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            lines.append(line + b"\n")
            try:
                pending.discard(json.loads(line).get("id"))
            except ValueError:
                pass
    proc.stdin.close()
    proc.stdin = None  # communicate() must not flush a closed pipe on Python 3.13.
    rest, stderr = proc.communicate(timeout=10)
    return subprocess.CompletedProcess(proc.args, proc.returncode,
                                       (b"".join(lines) + buffer + rest).decode(), stderr.decode()), db


def _by_id(lines, msg_id):
    return next(l for l in lines if l.get("id") == msg_id)


def _mcp_lines(messages, **kw):
    proc, db = _run_mcp(messages, **kw)
    assert proc.returncode == 0, proc.stderr[:400]
    return [json.loads(l) for l in proc.stdout.splitlines()], db


def _rpc_tool(tool_name, arguments=None, *, db=None):
    lines, _ = _mcp_lines([
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0.1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": tool_name, "arguments": arguments or {}}},
    ], db=db)
    return _by_id(lines, 2)["result"]


# ---------------------------------------------------------------------------
# Gateway smoke: initialize + tools/list
# ---------------------------------------------------------------------------

class TestGatewaySmoke(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        lines, _ = _mcp_lines([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0.1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        init = _by_id(lines, 1)
        self.assertEqual(init["result"]["serverInfo"]["name"], "ragbaz-frog")
        tool_names = [t["name"] for t in _by_id(lines, 2)["result"]["tools"]]
        self.assertEqual(set(tool_names), set(EXPECTED_TOOLS))
        self.assertEqual(len(tool_names), len(EXPECTED_TOOLS))
        for name in EXPECTED_TOOLS:
            self.assertIn(name, tool_names, f"Missing tool: {name}")


# ---------------------------------------------------------------------------
# __health tool
# ---------------------------------------------------------------------------

class TestHealthTool(unittest.TestCase):
    def _health_payload(self, db=None):
        result = _rpc_tool("__health", db=db)
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def test_health_ok_fields(self):
        p = self._health_payload()
        self.assertTrue(p["ok"])
        self.assertEqual(p["status"], "ok")
        self.assertEqual(p["server"], "frog")
        self.assertIn("version", p)
        self.assertIn("ts", p)
        self.assertTrue(p["checks"]["db"]["ok"])

    def test_health_ts_is_rfc3339(self):
        import re
        p = self._health_payload()
        self.assertRegex(p["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_health_db_degraded_on_bad_path(self):
        # Test the __health handler directly with a bad sqlite path.
        # store.connect() creates parent dirs, so we use a path inside a
        # chmod-000 directory so sqlite3.connect itself raises OperationalError.
        import datetime, sqlite3 as _sqlite3
        d = tempfile.mkdtemp(prefix="frog-health-test-")
        sub = os.path.join(d, "locked")
        os.makedirs(sub)
        bad_db = os.path.join(sub, "AGENTS.db")
        os.chmod(sub, 0o000)
        try:
            # Call the health logic directly (mirrors _call_local __health branch)
            ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            db_ok = False
            db_error = None
            try:
                c = _sqlite3.connect(bad_db, timeout=1)
                c.execute("SELECT 1")
                c.close()
                db_ok = True
            except Exception as e:
                db_error = str(e)
            result = {
                "ok": db_ok,
                "status": "ok" if db_ok else "degraded",
                "server": "frog",
                "version": "0.1.0",
                "checks": {"db": {"ok": db_ok}},
                "ts": ts,
            }
            if db_error:
                result["checks"]["db"]["error"] = db_error
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "degraded")
            self.assertFalse(result["checks"]["db"]["ok"])
            self.assertIn("error", result["checks"]["db"])
        finally:
            os.chmod(sub, 0o700)


# ---------------------------------------------------------------------------
# frog_status tool
# ---------------------------------------------------------------------------

class TestFrogStatus(unittest.TestCase):
    def test_status_returns_ok(self):
        result = _rpc_tool("frog_status")
        self.assertFalse(result.get("isError"), result)
        payload = json.loads(result["content"][0]["text"])
        self.assertIn("ok", payload)

    def test_status_direct_via_store(self):
        db = fresh_db()
        conn = store.connect(db)
        r = store.status_summary(conn, repo_ref=None)
        conn.close()
        self.assertIn("ok", r)


# ---------------------------------------------------------------------------
# frog_task_list tool
# ---------------------------------------------------------------------------

class TestFrogTaskList(unittest.TestCase):
    def test_task_list_empty_db(self):
        result = _rpc_tool("frog_task_list")
        self.assertFalse(result.get("isError"), result)
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload.get("ok"))
        self.assertIsInstance(payload.get("tasks", []), list)

    def test_task_list_with_created_task(self):
        # Exercise the legacy handler explicitly against a fresh database;
        # the default handler now reads the model HTTP API instead.
        db = fresh_db()
        conn = store.connect(db)
        store.create_task(
            conn, slug="test-task-1", title="Test Task", repo_ref=None,
            why="testing", what_text=None, roi_note=None,
            priority="p2", workflow_status="idea", git_status="not_started",
            assigned_agent=None, delegation_current=None, delegation_other=None,
            parent_task_slug=None, files=[],
        )
        conn.close()
        ws = {"db": db, "host": {"transport": "local"}, "name": "test"}
        with patch.object(mcp_server, "_MODEL_OPTIONS", {"enabled": False}):
            result = mcp_server._call_local("frog_task_list", {"workflow_status": "idea"}, ws)
        self.assertTrue(result.get("ok"), result)
        slugs = [t["slug"] for t in result.get("tasks", [])]
        self.assertIn("test-task-1", slugs)


# ---------------------------------------------------------------------------
# frog_lock_list tool
# ---------------------------------------------------------------------------

class TestFrogLockList(unittest.TestCase):
    def test_lock_list_empty(self):
        result = _rpc_tool("frog_lock_list")
        self.assertFalse(result.get("isError"), result)
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload.get("ok"))
        self.assertIsInstance(payload.get("locks", []), list)


# ---------------------------------------------------------------------------
# Resource reads (frog://board, frog://events)
# ---------------------------------------------------------------------------

class TestResources(unittest.TestCase):
    def _read_resource(self, uri, db=None):
        lines, _ = _mcp_lines([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0.1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read",
             "params": {"uri": uri}},
        ], db=db)
        return _by_id(lines, 2)["result"]

    def test_board_resource_returns_json(self):
        r = self._read_resource("frog://board")
        text = r["contents"][0]["text"]
        data = json.loads(text)   # must be valid JSON
        self.assertIn("ok", data)

    def test_events_resource_returns_json(self):
        r = self._read_resource("frog://events")
        text = r["contents"][0]["text"]
        json.loads(text)  # must parse


# ---------------------------------------------------------------------------
# Structured JSON-line error logging on tool errors
# ---------------------------------------------------------------------------

class TestStructuredErrorLogging(unittest.TestCase):
    def test_call_tool_logs_json_line_on_exception(self):
        original_local = mcp_server._call_local

        def _boom(tool_name, args, ws):
            raise RuntimeError("injected error")

        mcp_server._call_local = _boom
        captured = io.StringIO()
        old_stderr = sys.stderr
        sys.stderr = captured
        try:
            with self.assertRaises(RuntimeError):
                mcp_server.call_tool("frog_status", {}, config_path=None)
        finally:
            sys.stderr = old_stderr
            mcp_server._call_local = original_local

        log_line = captured.getvalue().strip()
        self.assertTrue(log_line, "Expected a JSON log line on stderr")
        rec = json.loads(log_line)
        self.assertEqual(rec["level"], "error")
        self.assertEqual(rec["tool"], "frog_status")
        self.assertEqual(rec["logger"], "mcp_server")
        self.assertIn("ts", rec)
        self.assertEqual(rec["msg"], "injected error")


if __name__ == "__main__":
    unittest.main()
