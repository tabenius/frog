"""Federated Frog authority observations for one Rebekah instance.

Frog remains the authority for its own tasks: writes go through the normal
local model backend. This module only observes that local state and pushes a
bounded, digest-verified ``frog.kanban-projection.v0`` snapshot to Dash, or
reads one back. Dash is never made a global master and never supplies task
semantics.

Transport follows :mod:`ragbaz_frog.model_client`: HTTPS or loopback HTTP,
no redirects, no proxies, bounded bodies. The Dash credential lives only in an
owner-only token file; it is never accepted in argv, a URL, a body or a log.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import os
import re
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import config as frog_config
from . import store

CONTRACT = "frog.authority.v1"
PROJECTION_SCHEMA = "frog.kanban-projection.v0"
WIRE_STATE_KEYS = (
    "schema", "source", "revision", "observed_at", "repositories", "cards", "events",
)
CACHE_SCHEMA = "frog.authority-cache.v1"
MAX_BODY = 256 * 1024
MAX_CARDS = 200
MAX_REPOSITORIES = 200
MAX_EVENTS = 50
TIMEOUT = 15
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
MODES = {"off", "dash", "local"}
LANES = ("idea", "blocked", "in_progress", "done")
PRIORITIES = {"p0", "p1", "p2", "p3"}
DEFAULT_LANES = [
    {"id": "idea", "title": "Idea / ready"},
    {"id": "blocked", "title": "Blocked"},
    {"id": "in_progress", "title": "In progress / review"},
    {"id": "done", "title": "Done / closed"},
]
HARD_CODES = frozenset({
    "rejected_token", "forbidden", "conflict", "stale_base", "wrong_schema",
    "digest_mismatch", "invalid_state", "invalid_config", "invalid_token",
    "unsafe_token_file", "missing_token", "invalid_url", "missing_url",
    "not_found", "invalid_request", "response_too_large", "not_json",
    "request_too_large", "unsupported_operation", "disabled",
})
SOFT_CODES = frozenset({"unreachable", "unavailable"})
_TOKEN_LEAK_PATTERN = re.compile(r"frg_[A-Za-z0-9_-]+")
_WORKSPACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CREDENTIAL_PATTERN = re.compile(r"^frg_[A-Za-z0-9_-]{1,64}_[A-Za-z0-9_-]{8,256}$")
ALLOWED_CONFIG_KEYS = frozenset({
    "mode", "url", "token_file", "workspace", "instance_id", "fallback_local",
    "interval_seconds", "state_file",
})


class AuthorityError(RuntimeError):
    """A refusal, conflict, protocol failure or transport failure.

    ``retryable`` is true only for a transport/Dash-unavailable condition:
    those are the only failures for which explicit local fallback is allowed.
    """

    def __init__(self, code: str, message: str, *, status: int | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable


def _redact(value: object, token: str | None = None) -> str:
    text = str(value)
    if token and token in text:
        text = text.replace(token, "<redacted>")
    return _TOKEN_LEAK_PATTERN.sub("<redacted>", text)


def _scrub_error(payload: dict, token: str | None = None) -> str:
    for key in ("error", "code", "message", "detail", "reason"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return _redact(value, token)
    return "unexpected Dash authority response"


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value or len(value) > 40:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.UTC)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


def _authority_home(environ: dict) -> Path:
    home = environ.get("FROG_HOME")
    return Path(home).expanduser() if home else Path.home() / ".config" / "frog"


def _main_config_section(path: str | None, environ: dict, home: Path) -> dict:
    """Read only the ``authority:`` section; never create or migrate config."""
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path).expanduser())
    if environ.get("FROG_CONFIG"):
        candidates.append(Path(environ["FROG_CONFIG"]).expanduser())
    if not candidates:
        candidates.extend(Path(p) for p in frog_config.CONFIG_SEARCH_PATHS)
        candidates.extend([home / "config.yaml", home / "config.json"])
    found = [candidate for candidate in candidates if candidate.exists()]
    if not found:
        return {}
    candidate = found[0]
    try:
        data = frog_config._load_config_file(candidate)
    except (ValueError, RuntimeError, OSError) as error:
        raise AuthorityError(
            "invalid_config", f"cannot read authority configuration: {type(error).__name__}"
        ) from None
    if not isinstance(data, dict):
        raise AuthorityError("invalid_config", "main config must be an object")
    section = data.get("authority") or {}
    if not isinstance(section, dict):
        raise AuthorityError("invalid_config", "authority config must be an object")
    return section


def load_config(*, config_path: str | None = None, authority_file: str | None = None,
                environ: dict | None = None) -> dict:
    """Resolve authority settings.

    Precedence: defaults < ``authority:`` in the main config < the dedicated
    ``authority.json`` < ``FROG_AUTHORITY_*`` overrides. No credential value
    is ever read from the environment or from a config file.
    """
    environ = os.environ if environ is None else environ
    home = _authority_home(environ)
    dedicated = Path(authority_file).expanduser() if authority_file else home / "authority.json"
    data = {
        "mode": "off",
        "url": "",
        "token_file": "",
        "workspace": "local",
        "instance_id": "",
        "fallback_local": False,
        "interval_seconds": 30,
        "state_file": "",
    }
    data.update(_main_config_section(config_path, environ, home))
    if dedicated.exists():
        try:
            file_data = json.loads(dedicated.read_text(encoding="utf-8"))
        except (ValueError, OSError) as error:
            raise AuthorityError(
                "invalid_config", f"cannot read authority file: {type(error).__name__}"
            ) from None
        if not isinstance(file_data, dict):
            raise AuthorityError("invalid_config", "authority file must be an object")
        data.update(file_data)
    env_map = {
        "FROG_AUTHORITY_MODE": "mode",
        "FROG_AUTHORITY_URL": "url",
        "FROG_AUTHORITY_TOKEN_FILE": "token_file",
        "FROG_AUTHORITY_WORKSPACE": "workspace",
        "FROG_AUTHORITY_INSTANCE_ID": "instance_id",
        "FROG_AUTHORITY_FALLBACK_LOCAL": "fallback_local",
    }
    for env_name, key in env_map.items():
        if env_name in environ:
            data[key] = environ[env_name]

    unknown = set(data) - ALLOWED_CONFIG_KEYS
    if "token" in data:
        raise AuthorityError("invalid_config", "authority credential must live in a token file")
    if unknown:
        raise AuthorityError("invalid_config", "unknown authority config keys are not accepted")
    if not isinstance(data["mode"], str) or data["mode"].lower() not in MODES:
        raise AuthorityError("invalid_config", "authority mode must be off, dash or local")
    data["mode"] = data["mode"].lower()
    if not isinstance(data["workspace"], str) or not _WORKSPACE_PATTERN.match(data["workspace"]):
        raise AuthorityError("invalid_config", "authority workspace must be a bounded identifier")
    instance_id = str(data["instance_id"] or "").strip().lower()
    if instance_id and not _UUID_PATTERN.match(instance_id):
        raise AuthorityError("invalid_config", "instance_id must be a lowercase UUID")
    if data["mode"] == "dash" and not instance_id:
        raise AuthorityError("invalid_config", "instance_id is required in dash mode")
    data["instance_id"] = instance_id
    if not isinstance(data["fallback_local"], bool):
        raw = str(data["fallback_local"]).strip().lower()
        if raw not in ("1", "true", "yes", "0", "false", "no"):
            raise AuthorityError("invalid_config", "fallback_local must be true or false")
        data["fallback_local"] = raw in ("1", "true", "yes")
    if _is_int(data["interval_seconds"]):
        interval = data["interval_seconds"]
    else:
        try:
            interval = int(data["interval_seconds"])
        except (TypeError, ValueError):
            raise AuthorityError("invalid_config", "interval_seconds must be an integer") from None
    if not 1 <= interval <= 86400:
        raise AuthorityError("invalid_config", "interval_seconds must be between 1 and 86400")
    data["interval_seconds"] = interval
    for key in ("url", "token_file", "state_file"):
        if data[key] is not None and not isinstance(data[key], str):
            raise AuthorityError("invalid_config", f"{key} must be a string")
        data[key] = (data[key] or "").strip()
    if data["url"]:
        data["url"] = endpoint(data["url"])
    if not data["state_file"]:
        data["state_file"] = str(home / "authority-state.json")
    data["_main_config_path"] = str(config_path) if config_path else None
    return data


def public_config(config: dict) -> dict:
    """Non-secret config summary, safe for JSON output and diagnostics."""
    return {
        "mode": config["mode"],
        "url": config["url"] or None,
        "workspace": config["workspace"],
        "instance_id": config.get("instance_id") or None,
        "token_configured": bool(config["token_file"]),
        "fallback_local": config["fallback_local"],
        "interval_seconds": config["interval_seconds"],
    }


def read_token(path: str | None) -> str:
    """Read the dedicated Dash credential from an owner-only regular file.

    ``FROG_AUTHORITY_TOKEN`` is deliberately not supported: only a 0600 file
    can supply the credential, and its value never enters argv or a URL.
    """
    if not path:
        raise AuthorityError("missing_token", "set token_file or FROG_AUTHORITY_TOKEN_FILE")
    if os.path.islink(Path(path).expanduser()):
        raise AuthorityError(
            "unsafe_token_file", "authority token file must be an owner-only regular file (0600)"
        )
    try:
        descriptor = os.open(
            Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except OSError:
        raise AuthorityError("missing_token", "authority token file is unreadable") from None
    with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
        metadata = os.fstat(handle.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077 or not metadata.st_mode & 0o400):
            raise AuthorityError(
                "unsafe_token_file",
                "authority token file must be an owner-only regular file (0600)",
            )
        token = handle.read(4097).strip()
    if not 32 <= len(token) <= 4096 or not _CREDENTIAL_PATTERN.match(token):
        raise AuthorityError("invalid_token", "authority credential has an invalid format")
    return token


def endpoint(url: str) -> str:
    """Accept only HTTPS, or plain HTTP to loopback; never credentials/query."""
    parts = urlsplit(str(url or "").strip())
    if not parts.scheme and not parts.netloc:
        raise AuthorityError("missing_url", "set url or FROG_AUTHORITY_URL")
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or parts.query or parts.fragment:
        raise AuthorityError("invalid_url", "authority URL must not carry credentials, query or fragment")
    if parts.scheme == "http" and host in LOOPBACK:
        pass
    elif parts.scheme != "https":
        raise AuthorityError("invalid_url", "authority URL must be https:// (plain http only on loopback)")
    if not host:
        raise AuthorityError("invalid_url", "authority URL must name a host")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def canonical_digest(state: dict) -> str:
    """SHA-256 of canonical JSON (sorted keys, no whitespace, UTF-8)."""
    body = json.dumps(
        state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def validate_state(state: object, *, check_future: bool = True,
                   now: dt.datetime | None = None) -> dict:
    """Validate and return a bounded ``frog.kanban-projection.v0`` state."""
    if not isinstance(state, dict):
        raise AuthorityError("invalid_state", "projection state must be an object")
    allowed = {
        "schema", "source", "revision", "observed_at", "repositories", "cards",
        "events", "read_only", "lanes", "counts",
    }
    required = {"schema", "source", "revision", "observed_at", "repositories", "cards", "events"}
    unknown = set(state) - allowed
    if unknown or not required <= set(state):
        raise AuthorityError("invalid_state", "projection state has unknown or missing fields")
    if state["schema"] != PROJECTION_SCHEMA:
        raise AuthorityError("wrong_schema", "unsupported projection schema")
    if not _text(state["source"], 64) or not state["source"]:
        raise AuthorityError("invalid_state", "invalid projection source")
    if not _is_int(state["revision"]) or state["revision"] < 0:
        raise AuthorityError("invalid_state", "projection revision must be a non-negative integer")
    observed = _parse_time(state["observed_at"])
    if observed is None:
        raise AuthorityError("invalid_state", "projection observed_at must be an ISO timestamp")
    if check_future:
        now = now or dt.datetime.now(dt.UTC)
        if observed > now + dt.timedelta(seconds=300):
            raise AuthorityError("invalid_state", "projection observed_at is in the future")
    if "read_only" in state and not isinstance(state["read_only"], bool):
        raise AuthorityError("invalid_state", "projection read_only must be a boolean")
    if "lanes" in state:
        lanes = state["lanes"]
        if not isinstance(lanes, list) or len(lanes) != 4:
            raise AuthorityError("invalid_state", "projection lanes are invalid")
        ids = []
        for lane in lanes:
            if (not isinstance(lane, dict) or lane.get("id") not in LANES
                    or not _text(lane.get("title"), 100)):
                raise AuthorityError("invalid_state", "projection lane is invalid")
            ids.append(lane["id"])
        if len(set(ids)) != 4:
            raise AuthorityError("invalid_state", "projection lanes are duplicated")
    if "counts" in state:
        counts = state["counts"]
        if not isinstance(counts, dict) or set(counts) - set(LANES) or any(
            not _is_int(value) for value in counts.values()
        ):
            raise AuthorityError("invalid_state", "projection counts are invalid")
    repos = state["repositories"]
    if not isinstance(repos, list) or len(repos) > MAX_REPOSITORIES:
        raise AuthorityError("invalid_state", "projection repositories exceed the bound")
    repo_ids = set()
    for repo in repos:
        if not isinstance(repo, dict) or set(repo) - {"id", "title", "repository"}:
            raise AuthorityError("invalid_state", "projection repository is invalid")
        if (not _text(repo.get("id"), 200) or not repo["id"]
                or not _text(repo.get("title"), 500)
                or (repo.get("repository") is not None and not _text(repo["repository"], 200))):
            raise AuthorityError("invalid_state", "projection repository is invalid")
        if repo["id"] in repo_ids:
            raise AuthorityError("invalid_state", "projection repositories are duplicated")
        repo_ids.add(repo["id"])
    cards = state["cards"]
    if not isinstance(cards, list) or len(cards) > MAX_CARDS:
        raise AuthorityError("invalid_state", "projection cards exceed the bound")
    card_keys = {
        "id", "title", "lane", "priority", "status", "assignee", "repository",
        "updated_at", "created_at", "status_observed_at", "unmet_dependencies",
        "dependencies", "blocks", "tags", "ready", "revision", "files",
    }
    card_ids = set()
    for card in cards:
        if not isinstance(card, dict) or set(card) - card_keys:
            raise AuthorityError("invalid_state", "projection card has unknown fields")
        if (not _text(card.get("id"), 200) or not card["id"]
                or not _text(card.get("title"), 500) or not card["title"]
                or card.get("lane") not in LANES
                or card.get("priority") not in PRIORITIES
                or not _text(card.get("status"), 200) or not card["status"]
                or not isinstance(card.get("ready"), bool)):
            raise AuthorityError("invalid_state", "projection card is invalid")
        if card["id"] in card_ids:
            raise AuthorityError("invalid_state", "projection cards are duplicated")
        card_ids.add(card["id"])
        for key in ("assignee", "repository"):
            if card.get(key) is not None and not _text(card[key], 200):
                raise AuthorityError("invalid_state", "projection card link is invalid")
        for key in ("created_at", "updated_at", "status_observed_at"):
            if card.get(key) is not None and _parse_time(card[key]) is None:
                raise AuthorityError("invalid_state", "projection card timestamp is invalid")
        for key in ("unmet_dependencies", "dependencies", "blocks", "tags"):
            values = card.get(key) or []
            if (not isinstance(values, list) or len(values) > 100
                    or any(not _text(value, 200) for value in values)):
                raise AuthorityError("invalid_state", "projection card links are invalid")
        files = card.get("files") or []
        if (not isinstance(files, list) or len(files) > 100
                or any(not _text(value, 500) for value in files)):
            raise AuthorityError("invalid_state", "projection card files are invalid")
        if "revision" in card and not _is_int(card["revision"]):
            raise AuthorityError("invalid_state", "projection card revision is invalid")
    events = state["events"]
    if not isinstance(events, list) or len(events) > MAX_EVENTS:
        raise AuthorityError("invalid_state", "projection events exceed the bound")
    event_keys = {"id", "cursor", "kind", "summary", "task_slug", "entity_id",
                  "actor", "created_at", "observed_at", "origin"}
    for event in events:
        if not isinstance(event, dict) or set(event) - event_keys:
            raise AuthorityError("invalid_state", "projection event is invalid")
        for key, limit in (("id", 200), ("cursor", 200), ("kind", 200),
                           ("summary", 500), ("task_slug", 200), ("entity_id", 200),
                           ("actor", 200), ("origin", 200)):
            if event.get(key) is not None and not _text(event[key], limit):
                raise AuthorityError("invalid_state", "projection event field is invalid")
        for key in ("created_at", "observed_at"):
            if event.get(key) is not None and _parse_time(event[key]) is None:
                raise AuthorityError("invalid_state", "projection event timestamp is invalid")
    canonical_digest(state)  # Reject NaN/Infinity and non-UTF-8 encodable values.
    if len(json.dumps(state, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_BODY:
        raise AuthorityError("invalid_state", "projection state exceeds the body cap")
    return state


def _bounded_projection(state: dict, *, check_future: bool = True) -> dict:
    """Normalise the existing model projection into the bounded push shape."""
    state = validate_state(state, check_future=check_future)
    bounded = {key: state[key] for key in (
        "schema", "source", "revision", "observed_at", "repositories", "cards", "events"
    )}
    bounded["read_only"] = True  # A pushed observation is read-only to Dash.
    bounded["lanes"] = state.get("lanes") or [dict(lane) for lane in DEFAULT_LANES]
    bounded["counts"] = {
        lane: sum(1 for card in bounded["cards"] if card["lane"] == lane) for lane in LANES
    }
    return validate_state(bounded, check_future=check_future)


def _wire_state(state: dict) -> dict:
    """The exact bounded projection Dash accepts; display-only fields are dropped.

    Dash requires exactly the seven contract fields and computes the digest over
    that object. Frog's local board additionally uses `read_only`, `lanes` and
    `counts`; those must never appear in a wire envelope or its digest.
    """
    state = validate_state(state)
    return {key: state[key] for key in WIRE_STATE_KEYS}


def _align_observation(state: dict, entry: dict | None) -> dict:
    """Keep the observation monotone across a switch to model-derived times."""
    if not entry:
        return state
    earlier = _parse_time(entry.get("observed_at"))
    current = _parse_time(state.get("observed_at"))
    if earlier and current and current < earlier:
        return validate_state(dict(state, observed_at=entry["observed_at"]))
    return state


def _stable_observed_at(state: dict) -> str | None:
    """Newest underlying task/event timestamp, or None when there is none.

    Using wall-clock time on every poll would change the digest of an otherwise
    unchanged board and make the conditional loop look stale at the same
    revision. The model's own timestamps are stable and advance only on real
    changes.
    """
    candidates = []
    for card in state.get("cards") or []:
        if isinstance(card, dict):
            candidates.extend([card.get("updated_at"), card.get("status_observed_at")])
    for event in state.get("events") or []:
        if isinstance(event, dict):
            candidates.append(event.get("created_at"))
    parsed = [(value, _parse_time(value)) for value in candidates]
    valid = [(value, moment) for value, moment in parsed if moment is not None]
    if not valid:
        return None
    _, latest = max(valid, key=lambda item: item[1])
    return latest.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_local_state(config: dict) -> dict:
    """Build a projection from the local model authority, not from Dash."""
    from . import model_backend
    from .model_client import board_projection

    options = model_backend.settings(
        config_path=config.get("_main_config_path"), workspace=config["workspace"]
    )
    backend = model_backend.Backend(options)
    try:
        state = board_projection(backend.client, config["workspace"], limit=MAX_CARDS)
        rows = backend.client.events(config["workspace"], limit=MAX_EVENTS)
    finally:
        backend.close()
    state["events"] = [
        {
            "id": str(row.get("cursor") or index),
            "cursor": str(row.get("cursor") or index),
            "kind": str(row.get("kind") or "task.observed"),
            "summary": str(row.get("summary") or "")[:500],
            "task_slug": row.get("entity_id"),
            "actor": row.get("actor"),
            "created_at": row.get("created_at") or row.get("observed_at"),
        }
        for index, row in enumerate(rows)
        if isinstance(row, dict)
    ]
    observed = _stable_observed_at(state)
    if observed:
        state["observed_at"] = observed
    return _bounded_projection(state)


def projection_to_board_snapshot(state: dict) -> dict:
    """Render a projection through the existing Frog board frame model."""
    state = validate_state(state, check_future=False)
    from .board_lanes import LANES as display_lanes, board_lane
    columns = {key: [] for key, _, _ in display_lanes}
    ready = []
    for card in state["cards"]:
        row = {
            "slug": card["id"],
            "title": card["title"],
            "priority": card["priority"],
            "workflow_status": card["status"],
            "assigned_agent": card.get("assignee"),
            "repo_path": card.get("repository"),
            "created_at": card.get("created_at"),
            "updated_at": card.get("updated_at"),
            "status_confidence_at": card.get("status_observed_at"),
            "unmet_deps": list(card.get("unmet_dependencies") or []),
        }
        lane = board_lane(card["status"], row["unmet_deps"], card["lane"])
        columns[lane].append(row)
        if lane == "ready":
            ready.append(card["id"])
    recent = []
    for event in state["events"]:
        created = event.get("created_at") or event.get("observed_at")
        if not isinstance(created, str):
            continue
        recent.append({
            "id": event.get("id") or event.get("cursor") or 0,
            "created_at": created,
            "kind": str(event.get("kind") or "task.observed"),
            "summary": str(event.get("summary") or ""),
            "task_slug": event.get("task_slug") or event.get("entity_id"),
            "actor": event.get("actor"),
        })
    recent.sort(key=lambda event: str(event["created_at"]))
    return {
        "ok": True,
        "columns": columns,
        "ready": ready,
        "recent": recent[-14:],
        "counts": {lane: len(rows) for lane, rows in columns.items()},
        "max_event_id": max((int(event["id"]) for event in recent
                             if str(event["id"]).isdigit()), default=0),
    }


class StateCache:
    """Owner-only local cache of the last observed Dash envelope."""

    def __init__(self, path: str | os.PathLike[str], workspace: str):
        self.path = Path(path).expanduser()
        self.workspace = workspace

    def load(self) -> dict:
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {}
        except OSError:
            raise AuthorityError("unsafe_cache_file", "authority state cache is unreadable") from None
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            metadata = os.fstat(handle.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or metadata.st_mode & 0o077):
                raise AuthorityError("unsafe_cache_file", "authority state cache must be owner-only")
            body = handle.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise AuthorityError("response_too_large", "authority state cache exceeds the read cap")
        try:
            data = json.loads(body)
        except ValueError:
            raise AuthorityError("wrong_schema", "authority state cache is not JSON") from None
        if (not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA
                or not isinstance(data.get("workspaces"), dict)):
            raise AuthorityError("wrong_schema", "authority state cache has an unexpected schema")
        return data

    def get(self) -> dict | None:
        entry = self.load().get("workspaces", {}).get(self.workspace)
        if entry is None:
            return None
        if not isinstance(entry, dict) or "state" not in entry:
            raise AuthorityError("wrong_schema", "authority state cache entry is invalid")
        validate_state(entry["state"], check_future=False)
        return entry

    def save(self, *, state: dict, revision: int, digest: str,
             base_revision: int | None, observed_at: str, origin: str | None = None,
             last_local_revision: int | None = None,
             pushed_revision: int | None = None) -> dict:
        entry = {
            "state": state,
            "revision": revision,
            "digest": digest,
            "base_revision": base_revision,
            "observed_at": observed_at,
            "origin": origin or "",
            "last_local_revision": last_local_revision if last_local_revision is not None else revision,
            "pushed_revision": pushed_revision if pushed_revision is not None else revision,
            "updated_at": _now(),
        }
        data = self.load()
        data["schema"] = CACHE_SCHEMA
        data.setdefault("workspaces", {})[self.workspace] = entry
        self._write(data)
        return entry

    def set_base(self, base_revision: int) -> None:
        data = self.load()
        entry = data.get("workspaces", {}).get(self.workspace)
        if not isinstance(entry, dict):
            return
        entry["base_revision"] = base_revision
        data["updated_at"] = _now()
        self._write(data)

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        body = json.dumps(data, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(body) > MAX_BODY:
            raise AuthorityError("response_too_large", "authority state cache exceeds the write cap")
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(body)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


class AuthorityClient:
    """Bounded HTTP client for the per-instance Dash authority endpoints."""

    def __init__(self, url: str, token: str | None = None, *, timeout: int = TIMEOUT,
                 opener=None):
        self.url = endpoint(url)
        self.token = token
        self.timeout = timeout
        self.opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def _request(self, method: str, path: str, *, body: dict | None = None,
                 headers: dict | None = None) -> tuple[int, dict]:
        data = None
        if body is not None:
            data = json.dumps(body, sort_keys=True, separators=(",", ":"),
                              allow_nan=False).encode("utf-8")
            if len(data) > MAX_BODY:
                raise AuthorityError("request_too_large", "authority push exceeds the body cap")
        request_headers = {"Accept": "application/json", "User-Agent": "frog-authority/1"}
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        if self.token:
            request_headers["Authorization"] = f"Bearer {self.token}"
        for key, value in (headers or {}).items():
            if value is not None:
                request_headers[key] = str(value)
        request = urllib.request.Request(f"{self.url}{path}", data=data,
                                         headers=request_headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return int(response.status), self._decode(response, allow_empty=response.status == 304)
        except urllib.error.HTTPError as error:
            status = int(error.code)
            try:
                payload = self._decode(error)
            except AuthorityError:
                payload = {}
            finally:
                error.close()
            return status, payload
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException):
            raise AuthorityError("unreachable", "Dash authority is unreachable", retryable=True) from None

    @staticmethod
    def _decode(response, *, allow_empty: bool = False) -> dict:
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise AuthorityError("response_too_large", "Dash authority response exceeded the read cap")
        if not body and allow_empty:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise AuthorityError("not_json", "Dash authority did not answer with JSON") from None
        if not isinstance(data, dict):
            raise AuthorityError("not_json", "Dash authority did not answer with an object")
        return data

    @staticmethod
    def _check(status: int, payload: dict, token: str | None = None) -> None:
        if status == 401:
            raise AuthorityError("rejected_token", "Dash rejected the authority credential", status=status)
        if status == 403:
            raise AuthorityError("forbidden", "Dash refused this authority workspace", status=status)
        if status == 404:
            raise AuthorityError("not_found", "unknown authority workspace or endpoint", status=status)
        if status == 409:
            raise AuthorityError("conflict", "Dash authority reported a conflict", status=status)
        if status in (400, 422):
            raise AuthorityError("invalid_request", _scrub_error(payload, token), status=status)
        if status == 429 or status >= 500:
            raise AuthorityError("unavailable", _scrub_error(payload, token), status=status, retryable=True)
        if status < 200 or status >= 300:
            raise AuthorityError("unavailable", f"Dash authority returned {status}", status=status)

    def _path(self, workspace: str, operation: str) -> str:
        return f"/api/frog-authority/{quote(workspace, safe='')}/{operation}"

    def status(self, workspace: str) -> dict:
        status, payload = self._request("GET", self._path(workspace, "status"))
        self._check(status, payload, self.token)
        if status != 200:
            raise AuthorityError("unavailable", "Dash authority status was unavailable", status=status)
        return validate_status(payload, workspace)

    def pull(self, workspace: str, *, if_none_match: str | None = None) -> dict:
        headers = {"If-None-Match": if_none_match} if if_none_match else None
        status, payload = self._request("GET", self._path(workspace, "pull"), headers=headers)
        if status == 304:
            return {"not_modified": True, "schema": CONTRACT}
        self._check(status, payload, self.token)
        if status != 200:
            raise AuthorityError("unavailable", "Dash authority pull was unavailable", status=status)
        return validate_pull(payload, workspace)

    def push(self, envelope: dict) -> dict:
        status, payload = self._request("POST", self._path(envelope["workspace"], "push"), body=envelope)
        if status == 409:
            code = str(payload.get("error") or payload.get("code") or "conflict")
            if code == "stale_base":
                raise AuthorityError("stale_base", "Dash snapshot base is stale", status=status)
            raise AuthorityError("conflict", "Dash authority refused the push", status=status)
        self._check(status, payload, self.token)
        if status != 200:
            raise AuthorityError("unavailable", "Dash authority push was unavailable", status=status)
        return validate_push_response(payload, envelope)


def _validate_envelope_shell(payload: dict, workspace: str) -> None:
    if not isinstance(payload, dict) or payload.get("schema") != CONTRACT:
        raise AuthorityError("wrong_schema", "unexpected authority envelope schema")
    allowed = {"schema", "instance_id", "workspace", "revision", "base_revision",
               "observed_at", "origin", "digest", "state", "found"}
    if set(payload) - allowed:
        raise AuthorityError("wrong_schema", "authority envelope has unknown fields")
    if payload.get("workspace") is not None and payload["workspace"] != workspace:
        raise AuthorityError("wrong_schema", "authority envelope names another workspace")


def validate_status(payload: dict, workspace: str) -> dict:
    # Dash's status endpoint returns metadata only, without the envelope schema
    # or workspace. Accept that documented shape as well as a schema-bearing
    # envelope, but stay strict about unknown fields and invalid metadata.
    if not isinstance(payload, dict):
        raise AuthorityError("wrong_schema", "authority status is not an object")
    if "schema" in payload and payload["schema"] != CONTRACT:
        raise AuthorityError("wrong_schema", "unexpected authority status schema")
    if payload.get("workspace") not in (None, workspace):
        raise AuthorityError("wrong_schema", "authority status names another workspace")
    found = payload.get("found")
    if not isinstance(found, bool):
        raise AuthorityError("wrong_schema", "authority status has no found flag")
    allowed = {"schema", "found", "revision", "digest", "observed_at", "origin",
               "instance_id", "workspace"}
    if set(payload) - allowed:
        raise AuthorityError("wrong_schema", "authority status has unknown fields")
    if not found:
        if any(payload.get(key) is not None for key in ("revision", "digest", "observed_at", "origin")):
            raise AuthorityError("wrong_schema", "empty authority status has metadata")
        return {"schema": CONTRACT, "found": False}
    required = {"revision", "digest", "observed_at", "origin"}
    if not required <= set(payload) or "state" in payload or "base_revision" in payload:
        raise AuthorityError("wrong_schema", "authority status has an unexpected shape")
    if not _is_int(payload["revision"]) or payload["revision"] < 0:
        raise AuthorityError("wrong_schema", "authority status revision is invalid")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(payload["digest"])):
        raise AuthorityError("wrong_schema", "authority status digest is invalid")
    if _parse_time(payload["observed_at"]) is None or not _text(payload["origin"], 200):
        raise AuthorityError("wrong_schema", "authority status metadata is invalid")
    return {"schema": CONTRACT, "found": True, "revision": payload["revision"],
            "digest": payload["digest"], "observed_at": payload["observed_at"],
            "origin": payload["origin"]}


def validate_pull(payload: dict, workspace: str) -> dict:
    _validate_envelope_shell(payload, workspace)
    # A full snapshot envelope is implicitly found; Dash only sets `found` on
    # the empty response. Accept both that documented shape and an explicit
    # found flag from older/mirror implementations.
    found = payload.get("found", True)
    if not isinstance(found, bool):
        raise AuthorityError("wrong_schema", "authority pull has an invalid found flag")
    if not found:
        if set(payload) - {"schema", "found"}:
            raise AuthorityError("wrong_schema", "authority pull has an unexpected shape")
        return {"schema": CONTRACT, "found": False}
    required = {"revision", "digest", "observed_at", "state"}
    if not required <= set(payload) or "base_revision" in payload:
        raise AuthorityError("wrong_schema", "authority pull has an unexpected shape")
    state = validate_state(payload["state"], check_future=False)
    if not _is_int(payload["revision"]) or payload["revision"] < 0:
        raise AuthorityError("wrong_schema", "authority pull revision is invalid")
    if _parse_time(payload["observed_at"]) is None:
        raise AuthorityError("wrong_schema", "authority pull observed_at is invalid")
    digest = payload["digest"]
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise AuthorityError("wrong_schema", "authority pull digest is invalid")
    if digest != canonical_digest(state):
        raise AuthorityError("digest_mismatch", "authority pull digest does not match its state")
    result = {"schema": CONTRACT, "found": True,
              "revision": payload["revision"], "digest": digest,
              "observed_at": payload["observed_at"], "state": state}
    if "origin" in payload:
        result["origin"] = payload["origin"]
    if "instance_id" in payload:
        result["instance_id"] = payload["instance_id"]
    return result


def validate_push_response(payload: dict, envelope: dict) -> dict:
    if not isinstance(payload, dict):
        raise AuthorityError("wrong_schema", "authority push response is not an object")
    if "schema" in payload:
        _validate_envelope_shell(payload, envelope["workspace"])
    revision = payload.get("revision", envelope["revision"])
    digest = payload.get("digest", envelope["digest"])
    if not _is_int(revision) or revision < envelope["revision"]:
        raise AuthorityError("wrong_schema", "authority push response revision is invalid")
    if digest != canonical_digest(envelope["state"]):
        raise AuthorityError("digest_mismatch", "authority push response digest does not match")
    return {"ok": True, "revision": revision, "digest": digest,
            "stored_revision": payload.get("revision", revision)}


def _client_for(config: dict, client=None) -> AuthorityClient:
    if client is not None:
        return client
    if config["mode"] != "dash":
        raise AuthorityError("unsupported_operation", "Dash authority requires mode=dash")
    if not config["url"]:
        raise AuthorityError("missing_url", "set url or FROG_AUTHORITY_URL")
    return AuthorityClient(config["url"], read_token(config["token_file"]))


def _cache_for(config: dict, cache=None) -> StateCache:
    return cache or StateCache(config["state_file"], config["workspace"])


def _error_payload(error: AuthorityError, config: dict | None = None) -> dict:
    payload = {
        "ok": False,
        "error": _redact(error),
        "code": error.code,
    }
    if error.status is not None:
        payload["status"] = error.status
    payload["retryable"] = error.retryable
    if config is not None:
        payload["config"] = public_config(config)
    return payload


def _fallback(config: dict, error: AuthorityError, local_state_fn):
    """Only transport/Dash-unavailable failures may use explicit local fallback."""
    if not config["fallback_local"] or error.code not in SOFT_CODES:
        raise error
    state = _bounded_projection((local_state_fn or default_local_state)(config))
    return state


def _local_payload(config: dict, state: dict, *, fallback: bool = False,
                   error_code: str | None = None) -> dict:
    return {
        "ok": True, "mode": config["mode"], "source": "local-frog",
        "workspace": config["workspace"], "found": True,
        "revision": state["revision"], "digest": canonical_digest(_wire_state(state)),
        "observed_at": state["observed_at"], "state": state,
        "board": projection_to_board_snapshot(state),
        "fallback": fallback, "degraded": error_code,
        "pushed": False,
    }


def status(config: dict, *, client=None, cache=None, local_state_fn=None) -> dict:
    """Report configured authority state without disclosing the credential."""
    cache = _cache_for(config, cache)
    summary = {"ok": True, "config": public_config(config)}
    if config["mode"] == "off":
        entry = cache.get()
        summary.update(found=bool(entry), source="off",
                       revision=entry["revision"] if entry else None,
                       digest=entry["digest"] if entry else None,
                       observed_at=entry["observed_at"] if entry else None)
        return summary
    if config["mode"] == "local":
        state = _bounded_projection((local_state_fn or default_local_state)(config))
        summary.update(found=True, source="local-frog", revision=state["revision"],
                       digest=canonical_digest(_wire_state(state)), observed_at=state["observed_at"])
        return summary
    dash_client = _client_for(config, client)
    try:
        remote = dash_client.status(config["workspace"])
    except AuthorityError as error:
        state = _fallback(config, error, local_state_fn)
        if state is None:
            raise
        summary.update(found=True, source="local-frog", fallback=True, degraded=error.code,
                       revision=state["revision"], digest=canonical_digest(_wire_state(state)),
                       observed_at=state["observed_at"])
        return summary
    summary.update(remote, source="dash", fallback=False)
    return summary


def pull(config: dict, *, client=None, cache=None, local_state_fn=None) -> dict:
    """Read the federated observation, rendering it as the existing board shape."""
    cache = _cache_for(config, cache)
    if config["mode"] == "off":
        return {"ok": True, "mode": "off", "source": "off", "found": False,
                "skipped": True, "workspace": config["workspace"]}
    if config["mode"] == "local":
        return _local_payload(config, _bounded_projection((local_state_fn or default_local_state)(config)))

    dash_client = _client_for(config, client)
    entry = cache.get()
    try:
        envelope = dash_client.pull(
            config["workspace"], if_none_match=entry["digest"] if entry else None
        )
    except AuthorityError as error:
        state = _fallback(config, error, local_state_fn)
        if state is None:
            raise
        return _local_payload(config, state, fallback=True, error_code=error.code)

    if envelope.get("not_modified"):
        if not entry:
            raise AuthorityError("wrong_schema", "Dash returned 304 without a cached snapshot")
        envelope = {
            "schema": CONTRACT, "found": True, "revision": entry["revision"],
            "digest": entry["digest"], "observed_at": entry["observed_at"],
            "state": entry["state"], "origin": entry.get("origin") or "",
        }
        envelope = validate_pull(envelope, config["workspace"])
    if not envelope["found"]:
        # A previously cached snapshot is gone: a new push must start at base 0.
        if entry:
            cache.set_base(0)
        return {
            "ok": True, "mode": config["mode"], "source": "dash", "found": False,
            "workspace": config["workspace"], "fallback": False, "state": None, "board": None,
        }
    cached = cache.save(
        state=envelope["state"], revision=envelope["revision"], digest=envelope["digest"],
        base_revision=envelope["revision"], observed_at=envelope["observed_at"],
        origin=envelope.get("origin") or "", last_local_revision=envelope["revision"],
        pushed_revision=envelope["revision"],
    )
    return {
        "ok": True, "mode": config["mode"], "source": "dash", "found": True,
        "workspace": config["workspace"], "revision": envelope["revision"],
        "digest": envelope["digest"], "observed_at": envelope["observed_at"],
        "origin": envelope.get("origin"), "state": envelope["state"],
        "board": projection_to_board_snapshot(envelope["state"]),
        "fallback": False, "cached": True, "base_revision": cached["base_revision"],
    }


def _make_envelope(config: dict, state: dict, base_revision: int) -> dict:
    state = _wire_state(state)
    return {
        "schema": CONTRACT,
        "instance_id": config["instance_id"],
        "workspace": config["workspace"],
        "revision": state["revision"],
        "base_revision": base_revision,
        "observed_at": state["observed_at"],
        "origin": store._box_id(),
        "digest": canonical_digest(state),
        "state": state,
    }


def push(config: dict, *, state: dict | None = None, client=None, cache=None,
         local_state_fn=None) -> dict:
    """Push the local observation with a conditional base revision.

    Local writes never depend on this call: the local model remains the
    instance authority. A transport failure with explicit fallback configured
    is reported, not hidden. Conflicts and credential/schema failures always
    propagate to the caller.
    """
    if config["mode"] == "off":
        return {"ok": True, "mode": "off", "source": "off", "pushed": False, "skipped": True}
    if config["mode"] != "dash":
        raise AuthorityError("unsupported_operation", "authority push requires mode=dash")
    cache = _cache_for(config, cache)
    entry = cache.get()
    if state is None:
        state = _bounded_projection((local_state_fn or default_local_state)(config))
    if entry:
        # Keep the instance revision monotone even if cards were removed. A new
        # card starts at revision 0, so a changed observation at the same card
        # revision still needs a fresh envelope revision to advance Dash.
        floor = max(int(entry.get("last_local_revision") or 0),
                    int(entry.get("revision") or 0))
        if canonical_digest(_wire_state(state)) != entry.get("digest"):
            # Dash may already carry this exact content at a higher envelope
            # revision. Adopt that revision instead of inventing another push.
            aligned = dict(_wire_state(state), revision=floor)
            if canonical_digest(aligned) == entry.get("digest"):
                state = validate_state(dict(state, revision=floor))
            elif state["revision"] <= floor:
                state = validate_state(dict(state, revision=floor + 1))
        elif state["revision"] < floor:
            state = validate_state(dict(state, revision=floor))
        state = _align_observation(state, entry)
    state = _wire_state(state)
    digest = canonical_digest(state)
    base = int((entry or {}).get("base_revision") or 0)
    previous = (entry or {}).get("pushed_revision")
    if entry and entry.get("digest") == digest and previous == state["revision"]:
        return {"ok": True, "mode": "dash", "source": "dash", "pushed": False,
                "unchanged": True, "revision": state["revision"], "digest": digest,
                "base_revision": base}
    envelope = _make_envelope(config, state, base)
    dash_client = _client_for(config, client)
    try:
        result = dash_client.push(envelope)
    except AuthorityError as error:
        if error.code in SOFT_CODES and config["fallback_local"]:
            return {
                "ok": True, "mode": "dash", "source": "local-frog", "pushed": False,
                "fallback": True, "degraded": error.code, "workspace": config["workspace"],
                "revision": state["revision"], "digest": digest,
                "message": "local authority retained; Dash push was not applied",
            }
        raise
    cache.save(
        state=state, revision=result["revision"], digest=result["digest"],
        base_revision=result["revision"], observed_at=state["observed_at"],
        origin=envelope["origin"], last_local_revision=state["revision"],
        pushed_revision=state["revision"],
    )
    return {
        "ok": True, "mode": "dash", "source": "dash", "pushed": True,
        "workspace": config["workspace"], "revision": result["revision"],
        "digest": result["digest"], "base_revision": base,
    }


def sync_once(config: dict, *, client=None, cache=None, local_state_fn=None) -> dict:
    """Pull first, then push a newer local observation with a conditional base.

    A ``stale_base`` refusal triggers one fresh pull. If the remote revision is
    at least as new as the local one, the newer Dash snapshot is cached (the
    reconciliation) and the push is refused: it is never overwritten silently.
    """
    if config["mode"] == "off":
        return {"ok": True, "mode": "off", "source": "off", "skipped": True, "pushed": False}
    if config["mode"] == "local":
        result = pull(config, client=client, cache=cache, local_state_fn=local_state_fn)
        return dict(result, pushed=False, synced=True)
    state = dict(_bounded_projection((local_state_fn or default_local_state)(config)))
    state = _align_observation(state, _cache_for(config, cache).get())
    digest = canonical_digest(_wire_state(state))
    try:
        observed = pull(config, client=client, cache=cache, local_state_fn=local_state_fn)
    except AuthorityError as error:
        if error.code in SOFT_CODES and config["fallback_local"]:
            return dict(_local_payload(config, state, fallback=True, error_code=error.code),
                        synced=True)
        raise
    remote_revision = int(observed.get("revision") or 0) if observed.get("found") else 0
    if observed.get("found"):
        if observed.get("digest") == digest:
            return dict(observed, pushed=False, unchanged=True, synced=True)
        # Our envelope revision is derived from the cached base; Dash may lead
        # by one revision for the same content. Compare content at the remote
        # revision before treating that as a genuine divergence.
        aligned = dict(_wire_state(state), revision=remote_revision)
        if canonical_digest(aligned) == observed.get("digest"):
            return dict(observed, pushed=False, unchanged=True, synced=True)
    remote_observed = _parse_time(observed.get("observed_at"))
    local_observed = _parse_time(state.get("observed_at"))
    local_is_newer = (local_observed is not None
                      and (remote_observed is None or local_observed > remote_observed))
    if observed.get("found") and remote_revision >= state["revision"] and not local_is_newer:
        return {
            "ok": False, "mode": config["mode"], "source": "dash", "code": "stale_base",
            "error": "Dash snapshot is newer; refusing to overwrite it",
            "reconciled": True, "pushed": False, "remote_revision": remote_revision,
            "local_revision": state["revision"], "remote": observed,
            "config": public_config(config),
        }
    entry = (_cache_for(config, cache)).get()
    if entry:
        revision = max(state["revision"], entry.get("last_local_revision", 0))
        if revision > state["revision"]:
            state = dict(state, revision=revision)
    try:
        pushed = push(config, state=state, client=client, cache=cache)
    except AuthorityError as error:
        if error.code != "stale_base":
            raise
        fresh = pull(config, client=client, cache=cache, local_state_fn=local_state_fn)
        fresh_revision = int(fresh.get("revision") or 0) if fresh.get("found") else 0
        if fresh_revision >= state["revision"]:
            return {
                "ok": False, "mode": config["mode"], "source": "dash", "code": "stale_base",
                "error": "Dash snapshot changed during push; refusing to overwrite it",
                "reconciled": True, "pushed": False, "remote_revision": fresh_revision,
                "local_revision": state["revision"], "remote": fresh,
                "config": public_config(config),
            }
        pushed = push(config, state=state, client=client, cache=cache)
    return dict(pushed, synced=True)


def sync_loop(config: dict, *, once=None, stop=None, max_cycles: int | None = None,
              sleep=None, on_result=None, interval: int | None = None) -> dict:
    """Run the sync engine until stopped, a hard refusal occurs, or ``max_cycles``.

    ``stop`` may be a ``threading.Event`` or a zero-argument callable; ``sleep``
    and ``once`` are injectable so the loop is testable without wall-clock waits.
    """
    run = once or (lambda settings: sync_once(settings))
    nap = sleep or time.sleep
    wait = interval if interval is not None else config["interval_seconds"]
    stopped = stop.is_set if isinstance(stop, threading.Event) else (stop or (lambda: False))
    cycles = 0
    last = None
    while not stopped():
        try:
            last = run(config)
        except AuthorityError as error:
            last = _error_payload(error, config)
            if on_result:
                on_result(last, cycles + 1)
            if error.code in HARD_CODES:
                break
        else:
            if on_result:
                on_result(last, cycles + 1)
        cycles += 1
        if last and last.get("ok") is False and last.get("code") in HARD_CODES:
            break
        if max_cycles is not None and cycles >= max_cycles:
            break
        if stopped():
            break
        nap(wait)
    return {"ok": True, "cycles": cycles, "stopped": bool(stopped()),
            "interval_seconds": wait, "last": last}


def error_payload(error: AuthorityError, config: dict | None = None) -> dict:
    """Public adapter for CLI error rendering (never echoes the credential)."""
    return _error_payload(error, config)
