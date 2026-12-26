"""Frog-side authority contract tests against a local mocked Dash HTTP server."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ragbaz_frog import authority, main_cli

TOKEN = "frg_testkey_0123456789abcdef0123456789abcdef"
INSTANCE = "934adeda-25ec-49cf-b9e2-9a4c7e83be6c"
OBSERVED = "2026-11-29T21:00:00Z"


def state(revision: int = 1, title: str = "alpha", observed: str = OBSERVED) -> dict:
    return {
        "schema": authority.PROJECTION_SCHEMA,
        "source": "frog-model",
        "revision": revision,
        "observed_at": observed,
        "repositories": [{"id": "frog", "title": "Frog"}],
        "cards": [{
            "id": "frog-1", "title": title, "lane": "idea", "priority": "p2",
            "status": "todo", "ready": True, "assignee": None,
            "repository": "frog", "created_at": observed,
            "updated_at": observed, "status_observed_at": observed,
            "unmet_dependencies": [], "dependencies": [], "blocks": [], "tags": [],
            "revision": revision,
        }],
        "events": [{
            "id": "9", "cursor": "9", "kind": "task.created",
            "summary": "created " + title, "task_slug": "frog-1",
            "created_at": observed,
        }],
    }


def envelope(snapshot: dict, *, revision: int | None = None,
             digest: str | None = None) -> dict:
    return {
        "schema": authority.CONTRACT,
        "revision": revision if revision is not None else snapshot["revision"],
        "digest": digest or authority.canonical_digest(snapshot),
        "observed_at": snapshot["observed_at"],
        "origin": "kali",
        "state": snapshot,
    }


class Fixture:
    def __init__(self):
        self.remote: dict | None = None
        self.stored_revision = 0
        self.status_code = 200
        self.pull_code = 200
        self.push_code = 200
        self.bad_digest = False
        self.stale_once = False
        self.echo_token_in_error = False
        self.redirect_once = False
        self.oversized_response = False
        self.requests: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def _reply(self, status_code: int, payload: dict | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _error_body(self, message: str) -> dict:
        if self.server.fixture.echo_token_in_error:
            message += " " + TOKEN
        return {"error": message}

    def _record(self, method: str, body: dict | None = None) -> bool:
        fixture = self.server.fixture
        fixture.requests.append({
            "method": method, "path": self.path,
            "headers": dict(self.headers), "body": body,
        })
        expected = "Bearer " + TOKEN
        if self.headers.get("Authorization") != expected:
            self._reply(401, self._error_body("bad credential"))
            return False
        return True

    def do_GET(self):
        fixture = self.server.fixture
        if not self._record("GET"):
            return
        if self.path.endswith("/status"):
            if fixture.redirect_once:
                fixture.redirect_once = False
                self.send_response(302)
                self.send_header("Location", "/elsewhere/status")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if fixture.oversized_response:
                body = json.dumps({"blob": "x" * (authority.MAX_BODY + 1)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if fixture.status_code != 200:
                self._reply(fixture.status_code, self._error_body("dash unavailable"))
                return
            if not fixture.remote:
                # Dash's documented status shape: metadata only, no envelope schema.
                self._reply(200, {"found": False, "revision": None, "digest": None,
                                  "observed_at": None, "origin": None})
                return
            snapshot = fixture.remote
            self._reply(200, {
                "found": True,
                "revision": snapshot["revision"],
                "digest": authority.canonical_digest(snapshot),
                "observed_at": snapshot["observed_at"], "origin": "kali",
            })
            return
        if self.path.endswith("/pull"):
            if fixture.pull_code != 200:
                self._reply(fixture.pull_code, self._error_body("dash unavailable"))
                return
            if not fixture.remote:
                self._reply(200, {"schema": authority.CONTRACT, "found": False})
                return
            snapshot = fixture.remote
            digest = authority.canonical_digest(snapshot)
            if self.headers.get("If-None-Match") == digest:
                self._reply(304)
                return
            payload = envelope(snapshot)
            if fixture.bad_digest:
                payload["digest"] = "sha256:" + "0" * 64
            self._reply(200, payload)
            return
        self._reply(404, {"error": "unknown endpoint"})

    def do_POST(self):
        fixture = self.server.fixture
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else {}
        if not self._record("POST", body):
            return
        if not self.path.endswith("/push"):
            self._reply(404, {"error": "unknown endpoint"})
            return
        if fixture.push_code != 200:
            self._reply(fixture.push_code, self._error_body("dash unavailable"))
            return
        if fixture.stale_once:
            fixture.stale_once = False
            self._reply(409, {"error": "stale_base"})
            return
        base = body.get("base_revision")
        if not authority._is_int(base) or base != fixture.stored_revision:
            self._reply(409, {"error": "stale_base"})
            return
        snapshot = body["state"]
        fixture.remote = snapshot
        fixture.stored_revision = body["revision"]
        self._reply(200, {
            "schema": authority.CONTRACT, "found": True,
            "revision": body["revision"], "digest": authority.canonical_digest(snapshot),
            "observed_at": body["observed_at"], "origin": "kali",
            "workspace": body["workspace"],
        })


class AuthorityContract(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="frog-authority-test-")
        self.fixture = Fixture()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.fixture = self.fixture
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.token_path = str(Path(self.home) / "authority-token")
        descriptor = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(TOKEN + "\n")
        self.environ = {
            "FROG_HOME": self.home,
            "FROG_AUTHORITY_URL": self.url,
            "FROG_AUTHORITY_TOKEN_FILE": self.token_path,
            "FROG_AUTHORITY_MODE": "dash",
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def config(self, **overrides):
        data = {
            "mode": "dash", "url": self.url, "token_file": self.token_path,
            "workspace": "local", "instance_id": INSTANCE,
            "fallback_local": False, "interval_seconds": 30,
            "state_file": str(Path(self.home) / "authority-state.json"),
        }
        data.update(overrides)
        return data

    def client(self):
        return authority.AuthorityClient(self.url, authority.read_token(self.token_path))

    def local_state(self, revision=9, title="local task"):
        return lambda _config: state(revision=revision, title=title,
                                     observed="2026-11-29T21:30:00Z")

    def test_config_defaults_precedence_and_validation(self):
        defaults = authority.load_config(environ={"FROG_HOME": self.home})
        self.assertEqual(defaults["mode"], "off")
        self.assertFalse(defaults["fallback_local"])
        self.assertEqual(defaults["interval_seconds"], 30)
        self.assertEqual(defaults["workspace"], "local")
        self.assertEqual(defaults["instance_id"], "")
        self.assertEqual(Path(defaults["state_file"]).parent, Path(self.home))

        main = Path(self.home) / "frog.json"
        main.write_text(json.dumps({"authority": {
            "mode": "local", "workspace": "main", "interval_seconds": 7,
        }}), encoding="utf-8")
        dedicated = Path(self.home) / "authority.json"
        dedicated.write_text(json.dumps({
            "mode": "dash", "workspace": "file", "url": self.url,
            "instance_id": INSTANCE,
        }), encoding="utf-8")
        merged = authority.load_config(
            config_path=str(main), authority_file=str(dedicated),
            environ={**self.environ, "FROG_AUTHORITY_WORKSPACE": "env",
                     "FROG_AUTHORITY_INSTANCE_ID": INSTANCE.upper(),
                     "FROG_AUTHORITY_FALLBACK_LOCAL": "yes"},
        )
        self.assertEqual(merged["mode"], "dash")
        self.assertEqual(merged["workspace"], "env")  # env beats both files
        self.assertEqual(merged["interval_seconds"], 7)  # main config survives
        self.assertTrue(merged["fallback_local"])
        self.assertEqual(merged["url"], self.url)
        self.assertEqual(merged["instance_id"], INSTANCE)  # env is lowercased

        with self.assertRaises(authority.AuthorityError) as caught:
            authority.load_config(environ={**self.environ, "FROG_AUTHORITY_MODE": "master"})
        self.assertEqual(caught.exception.code, "invalid_config")
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.load_config(authority_file=str(dedicated),
                                  environ={**self.environ, "FROG_AUTHORITY_WORKSPACE": "../etc"})
        self.assertEqual(caught.exception.code, "invalid_config")
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.load_config(authority_file=str(dedicated),
                                  environ={**self.environ, "FROG_AUTHORITY_INSTANCE_ID": "not-a-uuid"})
        self.assertEqual(caught.exception.code, "invalid_config")
        bad = Path(self.home) / "bad-authority.json"
        bad.write_text('{"token": "frg_x_y"}', encoding="utf-8")
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.load_config(authority_file=str(bad), environ=self.environ)
        self.assertEqual(caught.exception.code, "invalid_config")

    def test_stable_observed_at_uses_underlying_timestamps(self):
        projection = state()
        projection["cards"][0]["updated_at"] = "2026-11-29T21:30:00Z"
        projection["events"][0]["created_at"] = "2026-11-29T22:45:00Z"
        self.assertEqual(authority._stable_observed_at(projection),
                         "2026-11-29T22:45:00Z")
        empty = {"cards": [{"updated_at": None}], "events": []}
        self.assertIsNone(authority._stable_observed_at(empty))

    def test_align_observation_keeps_monotone_time(self):
        projection = state(observed="2026-11-29T21:00:00Z")
        entry = {"observed_at": "2026-11-29T22:00:00Z"}
        aligned = authority._align_observation(projection, entry)
        self.assertEqual(aligned["observed_at"], entry["observed_at"])
        self.assertEqual(projection["observed_at"], "2026-11-29T21:00:00Z")

    def test_token_file_permissions_and_no_environment_token(self):
        self.assertEqual(authority.read_token(self.token_path), TOKEN)
        self.assertEqual(stat.S_IMODE(os.stat(self.token_path).st_mode), 0o600)
        os.chmod(self.token_path, 0o644)
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.read_token(self.token_path)
        self.assertEqual(caught.exception.code, "unsafe_token_file")
        self.assertNotIn(TOKEN, str(caught.exception))
        os.chmod(self.token_path, 0o600)
        link = Path(self.home) / "authority-link"
        link.symlink_to(self.token_path)
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.read_token(str(link))
        self.assertEqual(caught.exception.code, "unsafe_token_file")
        with (patch.dict(os.environ, {"FROG_AUTHORITY_TOKEN": TOKEN}),
              self.assertRaises(authority.AuthorityError) as caught):
            authority.read_token(None)
        self.assertEqual(caught.exception.code, "missing_token")

    def test_canonical_digest_and_state_validation(self):
        expected = hashlib.sha256(
            b'{"a":1,"b":"\xc3\xa4","z":{"x":2}}'
        ).hexdigest()
        self.assertEqual(
            authority.canonical_digest({"z": {"x": 2}, "b": "ä", "a": 1}),
            "sha256:" + expected,
        )
        snapshot = state()
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.validate_state(dict(snapshot, unexpected=1))
        self.assertEqual(caught.exception.code, "invalid_state")
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.validate_state(dict(snapshot, schema="frog.kanban-projection.v9"))
        self.assertEqual(caught.exception.code, "wrong_schema")
        too_many = dict(snapshot, cards=[dict(snapshot["cards"][0], id=str(i))
                                         for i in range(201)])
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.validate_state(too_many)
        self.assertEqual(caught.exception.code, "invalid_state")

    def test_status_uses_header_token_and_never_returns_it(self):
        result = authority.status(self.config(), client=self.client())
        self.assertFalse(result["found"])
        request = self.fixture.requests[-1]
        self.assertTrue(request["path"].endswith("/status"))
        self.assertEqual(request["headers"]["Authorization"], "Bearer " + TOKEN)
        self.assertNotIn(TOKEN, request["path"])
        self.assertNotIn("token", request["headers"].get("Content-Type", ""))
        self.assertNotIn(TOKEN, json.dumps(authority.public_config(self.config())))

        self.fixture.remote = state()
        result = authority.status(self.config(), client=self.client())
        self.assertTrue(result["found"])
        self.assertEqual(result["revision"], 1)
        self.assertNotIn("state", result)

    def test_status_accepts_schema_bearing_and_rejects_wrong_schema(self):
        snapshot = state()
        schema_bearing = {
            "schema": authority.CONTRACT, "found": True,
            "revision": snapshot["revision"], "digest": authority.canonical_digest(snapshot),
            "observed_at": snapshot["observed_at"], "origin": "kali",
        }
        result = authority.validate_status(schema_bearing, "local")
        self.assertTrue(result["found"])
        self.assertEqual(result["schema"], authority.CONTRACT)
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.validate_status(dict(schema_bearing, schema="frog.authority.v2"), "local")
        self.assertEqual(caught.exception.code, "wrong_schema")

    def test_transport_rules_and_bounded_body(self):
        self.assertEqual(authority.endpoint("https://dash.ragbaz.cc/api/"),
                         "https://dash.ragbaz.cc/api")
        self.assertEqual(authority.endpoint("http://127.0.0.1:9/"),
                         "http://127.0.0.1:9")
        for url in ("http://dash.ragbaz.cc", "https://user:pw@dash.ragbaz.cc",
                    "https://dash.ragbaz.cc?x=1"):
            with self.assertRaises(authority.AuthorityError) as caught:
                authority.endpoint(url)
            self.assertEqual(caught.exception.code, "invalid_url")

        self.fixture.redirect_once = True
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.status(self.config(), client=self.client())
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertEqual(len(self.fixture.requests), 1)  # redirect was not followed

        self.fixture.oversized_response = True
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.status(self.config(), client=self.client())
        self.assertEqual(caught.exception.code, "response_too_large")

    def test_conditional_push_success_base_and_no_secret_in_body(self):
        first = authority.push(self.config(), state=state(), client=self.client())
        self.assertTrue(first["pushed"])
        self.assertEqual(first["base_revision"], 0)
        body = self.fixture.requests[-1]["body"]
        self.assertEqual(body["base_revision"], 0)
        self.assertEqual(body["instance_id"], INSTANCE)
        self.assertNotIn(TOKEN, json.dumps(body))
        self.assertEqual(self.fixture.stored_revision, 1)

        second = authority.push(self.config(), state=state(revision=2, title="beta"),
                                client=self.client())
        self.assertTrue(second["pushed"])
        self.assertEqual(self.fixture.requests[-1]["body"]["base_revision"], 1)
        self.assertEqual(self.fixture.stored_revision, 2)

    def test_wire_envelope_drops_display_only_projection_fields(self):
        local = authority._bounded_projection(state())
        self.assertTrue({"read_only", "lanes", "counts"} <= set(local))
        envelope = authority._make_envelope(self.config(), local, 0)
        self.assertEqual(set(envelope["state"]), set(authority.WIRE_STATE_KEYS))
        self.assertEqual(envelope["digest"], authority.canonical_digest(envelope["state"]))
        self.assertEqual(envelope["instance_id"], INSTANCE)

    def test_stale_base_refuses_or_retries_with_fresh_base(self):
        config = self.config()
        client = self.client()
        authority.push(config, state=state(), client=client)
        self.fixture.remote = state(revision=5, title="remote-wins")
        self.fixture.stored_revision = 5
        local = state(revision=2, title="local-loses")
        result = authority.sync_once(config, client=client, local_state_fn=lambda _: local)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "stale_base")
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["remote"]["revision"], 5)
        self.assertEqual(len([r for r in self.fixture.requests if r["method"] == "POST"]), 1)
        cached = authority.StateCache(config["state_file"], "local").get()
        self.assertEqual(cached["revision"], 5)
        self.assertEqual(cached["state"]["cards"][0]["title"], "remote-wins")

        # A genuinely newer local revision retries once with the fresh base.
        self.fixture.stale_once = True
        newer = state(revision=7, title="local-wins")
        result = authority.sync_once(config, client=client, local_state_fn=lambda _: newer)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["pushed"])
        pushes = [r["body"] for r in self.fixture.requests
                  if r["method"] == "POST" and r["body"]]
        self.assertEqual(pushes[-1]["base_revision"], 5)
        self.assertEqual(self.fixture.stored_revision, 7)

    def test_revision_only_difference_is_unchanged(self):
        config = self.config()
        client = self.client()
        self.fixture.remote = state(revision=5, title="same")
        self.fixture.stored_revision = 5
        local = state(revision=4, title="same")
        for card in local["cards"]:
            card["revision"] = 5
        result = authority.sync_once(config, client=client, local_state_fn=lambda _: local)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["unchanged"])
        self.assertFalse(result["pushed"])
        self.assertEqual(len([r for r in self.fixture.requests if r["method"] == "POST"]), 0)

    def test_equal_revision_with_newer_local_observation_pushes(self):
        config = self.config()
        client = self.client()
        self.fixture.remote = state(revision=5, title="remote-wins")
        self.fixture.stored_revision = 5
        # A new card starts at revision 0: the observation may change while the
        # highest card revision stays put. The newer timestamp must still push.
        local = state(revision=5, title="local-wins",
                      observed="2026-11-29T21:05:00Z")
        result = authority.sync_once(config, client=client, local_state_fn=lambda _: local)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["pushed"])
        pushes = [r["body"] for r in self.fixture.requests
                  if r["method"] == "POST" and r["body"]]
        self.assertEqual(pushes[-1]["base_revision"], 5)
        self.assertEqual(pushes[-1]["revision"], 6)
        self.assertEqual(self.fixture.stored_revision, 6)

    def test_equal_revision_with_older_local_observation_refuses(self):
        config = self.config()
        client = self.client()
        self.fixture.remote = state(revision=5, title="remote-wins",
                                    observed="2026-11-29T21:05:00Z")
        self.fixture.stored_revision = 5
        local = state(revision=5, title="local-loses", observed=OBSERVED)
        result = authority.sync_once(config, client=client, local_state_fn=lambda _: local)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "stale_base")
        self.assertEqual(self.fixture.stored_revision, 5)

    def test_pull_renders_caches_and_handles_304(self):
        config = self.config()
        self.fixture.remote = state(revision=3, title="render-me")
        result = authority.pull(config, client=self.client())
        self.assertTrue(result["found"])
        self.assertEqual(result["board"]["columns"]["ready"][0]["slug"], "frog-1")
        self.assertEqual(result["board"]["ready"], ["frog-1"])
        cache_path = Path(config["state_file"])
        self.assertTrue(cache_path.exists())
        self.assertEqual(stat.S_IMODE(cache_path.stat().st_mode), 0o600)

        cached = authority.pull(config, client=self.client())
        self.assertTrue(cached["found"])
        self.assertEqual(self.fixture.requests[-1]["headers"].get("If-None-Match"),
                         result["digest"])
        self.assertEqual(cached["digest"], result["digest"])

        with patch.dict(os.environ, self.environ, clear=True):
            config_file = Path(self.home) / "cli-config.json"
            config_file.write_text(json.dumps({"authority": {
                "mode": "dash", "url": self.url, "token_file": self.token_path,
                "workspace": "local", "instance_id": INSTANCE,
                "state_file": config["state_file"],
            }}), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main_cli.main(["--no-color", "--config", str(config_file),
                                    "authority", "pull"])
            self.assertEqual(rc, 0, out.getvalue())
            self.assertIn("render-me", out.getvalue())
            self.assertIn("source:", out.getvalue())
            self.assertNotIn(TOKEN, out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main_cli.main(["--config", str(config_file), "authority",
                                    "pull", "--json"])
            self.assertEqual(rc, 0, out.getvalue())
            body = json.loads(out.getvalue())
            self.assertEqual(body["state"]["cards"][0]["title"], "render-me")
            self.assertIn("board", body)
            self.assertNotIn(TOKEN, out.getvalue())

    def test_fallback_only_for_transport_failures(self):
        config = self.config(fallback_local=True)
        local = self.local_state()
        self.fixture.pull_code = 503
        result = authority.pull(config, client=self.client(), local_state_fn=local)
        self.assertTrue(result["fallback"])
        self.assertEqual(result["source"], "local-frog")
        self.assertEqual(result["degraded"], "unavailable")
        self.assertEqual(result["state"]["cards"][0]["title"], "local task")

        for code, expected in ((401, "rejected_token"), (403, "forbidden"),
                               (409, "conflict")):
            self.fixture.pull_code = code
            with self.assertRaises(authority.AuthorityError) as caught:
                authority.pull(config, client=self.client(), local_state_fn=local)
            self.assertEqual(caught.exception.code, expected)

        self.fixture.pull_code = 200
        self.fixture.remote = state()
        self.fixture.bad_digest = True
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.pull(config, client=self.client(), local_state_fn=local)
        self.assertEqual(caught.exception.code, "digest_mismatch")

        self.fixture.bad_digest = False
        strict = self.config(fallback_local=False)
        self.fixture.pull_code = 503
        with self.assertRaises(authority.AuthorityError) as caught:
            authority.pull(strict, client=self.client(), local_state_fn=local)
        self.assertEqual(caught.exception.code, "unavailable")

        # A transport failure on push is reported, with local authority intact.
        self.fixture.push_code = 503
        self.fixture.pull_code = 200
        pushed = authority.push(config, state=state(), client=self.client(),
                                local_state_fn=local)
        self.assertFalse(pushed["pushed"])
        self.assertTrue(pushed["fallback"])

    def test_sync_loop_stops_on_signal_and_hard_refusal(self):
        calls = []
        sleeps = []
        stop_calls = [0]

        def stop():
            stop_calls[0] += 1
            return stop_calls[0] >= 4  # checked before and after each cycle

        result = authority.sync_loop(
            self.config(), once=lambda _config: {"ok": True},
            stop=stop, sleep=sleeps.append, on_result=lambda *_: calls.append(1),
        )
        self.assertEqual(result["cycles"], 2)
        self.assertEqual(calls, [1, 1])
        self.assertEqual(sleeps, [30])

        hard = authority.sync_loop(
            self.config(),
            once=lambda _config: authority.error_payload(
                authority.AuthorityError("rejected_token", "no")
            ),
            sleep=sleeps.append,
        )
        self.assertEqual(hard["cycles"], 1)
        self.assertEqual(hard["last"]["code"], "rejected_token")
        self.assertEqual(len(sleeps), 1)

    def test_cli_help_completion_and_default_off_mode(self):
        reference = main_cli._command_reference(main_cli.build_parser())
        for command in ("`frog authority`", "`frog authority status`",
                        "`frog authority push`", "`frog authority pull`",
                        "`frog authority sync`"):
            self.assertIn(command, reference)
        self.assertIn("authority", main_cli.cli_completion.TOP_LEVEL)
        self.assertIn("authority)", main_cli.cli_completion.completion_script(
            "bash", repo_actions=set(), repo_names="", workspace_names=[],
            registered_files="",
        ))

        empty = Path(self.home) / "empty-config.json"
        empty.write_text("{}", encoding="utf-8")
        out = io.StringIO()
        with (patch.dict(os.environ, {"FROG_HOME": self.home,
                                      "FROG_CONFIG": str(empty)}, clear=True),
              contextlib.redirect_stdout(out)):
            rc = main_cli.main(["--config", str(empty), "authority", "status", "--json"])
        self.assertEqual(rc, 0, out.getvalue())
        body = json.loads(out.getvalue())
        self.assertEqual(body["config"]["mode"], "off")
        self.assertFalse(body["found"])
        self.assertEqual(self.fixture.requests, [])

        out = io.StringIO()
        with (patch.dict(os.environ, {"FROG_HOME": self.home,
                                      "FROG_CONFIG": str(empty)}, clear=True),
              contextlib.redirect_stdout(out)):
            rc = main_cli.main(["--config", str(empty), "authority", "pull", "--json"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertTrue(json.loads(out.getvalue())["skipped"])
        self.assertEqual(self.fixture.requests, [])

    def test_no_token_leak_when_dash_echoes_credential(self):
        self.fixture.echo_token_in_error = True
        self.fixture.pull_code = 422  # invalid_request echoes the server error text
        with patch.dict(os.environ, self.environ, clear=True):
            config_file = Path(self.home) / "cli-config.json"
            config_file.write_text(json.dumps({"authority": {
                "mode": "dash", "url": self.url, "token_file": self.token_path,
                "workspace": "local", "instance_id": INSTANCE,
            }}), encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main_cli.main(["--config", str(config_file), "authority",
                                    "pull", "--json"])
        self.assertEqual(rc, 1)
        self.assertNotIn(TOKEN, out.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())
        self.assertIn("<redacted>", out.getvalue())
        for request in self.fixture.requests:
            self.assertNotIn(TOKEN, request["path"])
            self.assertNotIn(TOKEN, json.dumps(request["body"]))


if __name__ == "__main__":
    unittest.main()
