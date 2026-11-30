from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from ragbaz_frog import DEFAULT_DB_PATH as _COMPILED_DEFAULT_DB_PATH

DEFAULT_DB_PATH = os.environ.get("FROG_DB_PATH") or _COMPILED_DEFAULT_DB_PATH
from ragbaz_frog import config as frog_config
from ragbaz_frog import store
from ragbaz_frog.mcp_contract import shared_specs, validate_arguments

DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
SERVER_INFO = {"name": "ragbaz-frog", "version": "0.1.0"}
_LOG_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}


def _log(level: str, message: str, **fields) -> None:
    configured = os.environ.get("FROG_MCP_LOG", "warn").lower()
    if _LOG_LEVELS.get(level, 99) < _LOG_LEVELS.get(configured, 30):
        return
    payload = {"level": level, "message": message, **fields}
    sys.stderr.write(json.dumps(payload, sort_keys=True) + "\n")
    sys.stderr.flush()


def _native_tool_specs() -> list[dict]:
    return [
        {
            'name':'frog_task_verify',
            'description':'Run an allowlisted model-server build target for the current task revision.',
            'inputSchema':{'type':'object','properties':{'workspace':{'type':'string'},'slug':{'type':'string'},'target':{'type':'string'}},'required':['slug']},
        },
        {
            'name':'frog_provider_import',
            'description':'Import normalized provider items through the model API; each new item needs repo_ref.',
            'inputSchema':{'type':'object','properties':{'workspace':{'type':'string'},'source':{'type':'string'},'items':{'type':'array','items':{'type':'object'}}},'required':['source','items']},
        },
        {
            'name':'frog_provider_outbox',
            'description':'List model tasks owned by an external provider, with original external IDs.',
            'inputSchema':{'type':'object','properties':{'workspace':{'type':'string'},'source':{'type':'string'}},'required':['source']},
        },
        {
            'name':'frog_lock_renew',
            'description':'Renew an active model lease with its fencing ID.',
            'inputSchema':{'type':'object','properties':{'workspace':{'type':'string'},'lock_id':{'type':'string'},'lease_seconds':{'type':'integer'}},'required':['lock_id']},
        },
        {
            "name": "frog_status",
            "description": "Show workspace or repo-scoped task and lock summary.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                },
            },
        },
        {
            "name": "frog_repo_list",
            "description": "List discovered repos for a workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "include_third_party": {"type": "boolean"},
                },
            },
        },
        {
            "name": "frog_repo_info",
            "description": "Show metadata and counts for one repo.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                },
                "required": ["repo_ref"],
            },
        },
        {
            "name": "frog_repo_discover",
            "description": "Discover repos under a workspace or root path and update AGENTS.db.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "root": {"type": "string"},
                    "scan": {"type": "boolean"},
                },
            },
        },
        {
            "name": "frog_repo_targets",
            "description": "List detected targets for one repo.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                },
                "required": ["repo_ref"],
            },
        },
        {
            "name": "frog_unit_discover",
            "description": "Discover nested units inside one repo or across all repos.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "all_repos": {"type": "boolean"},
                },
            },
        },
        {
            "name": "frog_unit_list",
            "description": "List units inside one repo or across the workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                },
            },
        },
        {
            "name": "frog_task_list",
            "description": "List tasks, optionally scoped by repo, workflow status, or assigned agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "workflow_status": {"type": "string"},
                    "assigned_agent": {"type": "string"},
                },
            },
        },
        {
            "name": "frog_lock_list",
            "description": "List active or historical locks.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "include_inactive": {"type": "boolean"},
                },
            },
        },
        {
            "name": "frog_log_tail",
            "description": "Show recent event log entries.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1},
                },
            },
        },
        {
            "name": "frog_task_claim",
            "description": "Atomically take ownership + the scoped lock + mark a task in_progress.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "agent": {"type": "string"},
                    "lock_kind": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "allow_parallel": {"type": "boolean"},
                    "force": {"type": "boolean"},
                },
                "required": ["slug", "agent"],
            },
        },
        {
            "name": "frog_task_status",
            "description": "Read or change a task workflow status using the observed revision; done requires fenced task finish.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "workflow_status": {"type": "string"},
                },
                "required": ["slug"],
            },
        },
        {
            "name": "frog_task_finish",
            "description": "Verify (affected build/test) then mark done, release locks, report unblocked dependents.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "agent": {"type": "string"},
                    "verify": {"type": "boolean"},
                    "lease_id": {"type": "string"},
                },
                "required": ["slug", "agent"],
            },
        },
        {
            "name": "frog_task_takeover",
            "description": "Explicitly take over an inactive assignment with a matching lease, reason and audit record.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "lease_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "agent": {"type": "string"},
                },
                "required": ["slug", "lease_id", "reason"],
            },
        },
        {
            "name": "frog_task_takeovers",
            "description": "Read the audited takeover history for one task.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                },
                "required": ["slug"],
            },
        },
        {
            "name": "frog_task_create",
            "description": "Create a task slice.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "why": {"type": "string"},
                    "what": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "priority": {"type": "string"},
                },
                "required": ["slug", "title"],
            },
        },
        {
            "name": "frog_task_edit",
            "description": "Edit mutable task fields with an audit event; model edits use revision checks.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "why": {"type": "string"},
                    "what": {"type": "string"},
                    "roi_note": {"type": "string"},
                    "priority": {"type": "string"},
                    "actor": {"type": "string"},
                },
                "required": ["slug"],
            },
        },
        {
            "name": "frog_task_dependency",
            "description": "Declare task A depends_on task B.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "depends_on": {"type": "string"},
                    "relation": {"type": "string"},
                },
                "required": ["slug", "depends_on"],
            },
        },
        {
            "name": "frog_task_dependency_remove",
            "description": "Remove a task dependency edge, logged as an event.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "depends_on": {"type": "string"},
                },
                "required": ["slug", "depends_on"],
            },
        },
        {
            "name": "frog_task_conflict_remove",
            "description": "Remove a task conflict edge, logged as an event.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "slug": {"type": "string"},
                    "conflicts_with": {"type": "string"},
                },
                "required": ["slug", "conflicts_with"],
            },
        },
        {
            "name": "frog_lock_acquire",
            "description": "Acquire a coordination lock (atomic; conflicts return ok=false).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "scope_key": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "lock_kind": {"type": "string"},
                    "lease_seconds": {"type": "integer"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "agent": {"type": "string"},
                    "reason": {"type": "string"},
                    "force": {"type": "boolean"},
                },
                "required": ["scope_key", "lock_kind", "agent"],
            },
        },
        {
            "name": "frog_lock_release",
            "description": "Release a coordination lock by id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "lock_id": {"type": ["integer", "string"]},
                    "force": {"type": "boolean"},
                    "agent": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["lock_id"],
            },
        },
        {
            "name": "frog_task_next",
            "description": "Highest-ROI unblocked task slice an agent can safely take now (deps/conflicts/locks/ownership aware).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "agent": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["agent"],
            },
        },
        {
            "name": "frog_lock_audit",
            "description": "Flag working-tree changes not covered by an active lock held by the acting agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "agent": {"type": "string"},
                },
                "required": ["agent"],
            },
        },
        {
            "name": "frog_repo_affected",
            "description": "Targets affected by working-tree / since-REF changes (+ declared downstream repos).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "repo_ref": {"type": "string"},
                    "since": {"type": "string"},
                },
                "required": ["repo_ref"],
            },
        },
        {
            "name": "__health",
            "description": "Health check: server status, version, db connectivity, timestamp.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "frog_workspace_list",
            "description": "List configured frog workspaces.",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]


def _tool_specs() -> list[dict]:
    specs = {spec['name']: spec for spec in _native_tool_specs()}
    specs.update({spec['name']: spec for spec in shared_specs()})
    readonly = {'frog_status', 'frog_repo_list', 'frog_repo_info', 'frog_repo_targets',
                'frog_unit_list', 'frog_task_list', 'frog_lock_list', 'frog_log_tail',
                'frog_task_next', 'frog_lock_audit', 'frog_repo_affected', '__health',
                'frog_workspace_list', 'frog_provider_outbox'}
    for name, spec in specs.items():
        spec.setdefault('annotations', {'readOnlyHint': name in readonly,
            'destructiveHint': name not in readonly, 'idempotentHint': name in readonly,
            'openWorldHint': False})
    return list(specs.values())


def _remote_dispatch(workspace: dict, argv: list[str]) -> dict:
    remote_argv = [workspace["frog_bin"], "--db", workspace["db"], "--json", *argv]
    proc = subprocess.run(
        ["ssh", workspace["host"]["ssh_target"], shlex.join(remote_argv)],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "error": f"remote frog failed on workspace {workspace['name']}",
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {
            "ok": False,
            "error": "remote frog returned non-JSON output",
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }


# What `frog --db PATH --config FILE mcp serve` was started with. An explicit
# --db wins over every configured workspace, as it does for the CLI; without
# one, the configured local workspace's database is used before the built-in
# default (/data/src/AGENTS.db, which need not exist on this host).
_DB_OVERRIDE: str | None = None
_CONFIG_PATH: str | None = None
_MODEL_OPTIONS = None


def _default_db() -> str:
    if _DB_OVERRIDE:
        return _DB_OVERRIDE
    workspace = frog_config.resolve_workspace(None, _CONFIG_PATH)
    if workspace and workspace["host"].get("transport", "local") == "local":
        return workspace["db"]
    return DEFAULT_DB_PATH


def _src_root() -> str:
    """The configured local workspace's root (for AGENTS.md)."""
    workspace = frog_config.resolve_workspace(None, _CONFIG_PATH)
    if workspace and workspace["host"].get("transport", "local") == "local":
        return workspace["root"]
    return str(store.workspace_root())


def _workspace(name: str | None, config_path: str | None) -> dict | None:
    return frog_config.resolve_workspace(name, config_path)


def _with_conn(db_path: str, fn):
    conn = store.connect(db_path)
    try:
        return fn(conn)
    finally:
        conn.close()


_MODEL_TASK_COMMANDS = {
    "frog_task_claim": "claim",
    "frog_task_status": "status",
    "frog_task_takeover": "takeover",
    "frog_task_takeovers": "takeovers",
    "frog_task_finish": "finish",
}


def _model_task_args(tool_name: str, arguments: dict):
    from types import SimpleNamespace

    values = dict(
        command="task",
        task_command=_MODEL_TASK_COMMANDS[tool_name],
        slug=None,
        agent="local-client",
        file=[],
        force=False,
        allow_parallel=False,
        lock_kind="exclusive",
        no_verify=False,
        lease_id=None,
        reason=None,
        workflow_status=None,
        git_status=None,
        note=None,
    )
    values.update({key: value for key, value in arguments.items() if key != "workspace"})
    if "verify" in values:
        values["no_verify"] = not bool(values.pop("verify"))
    return SimpleNamespace(**values)


def _call_local(tool_name: str, arguments: dict, workspace: dict | None):
    from .model_backend import Backend, settings
    options = _MODEL_OPTIONS or settings(config_path=_CONFIG_PATH, legacy_db=_DB_OVERRIDE is not None)
    if tool_name.startswith('dash_'):
        from .mcp_local_reads import read_local_instance
        identity = ('model:' + options.get('url', '') + ':' + str(options.get('workspace', 'default'))
                    if options['enabled'] else str(Path(_DB_OVERRIDE or (workspace['db'] if workspace else _default_db())).resolve()))
        return read_local_instance(tool_name, arguments, identity,
            lambda name, args: _call_local(name, args, workspace))
    if options['enabled']:
        backend = Backend(options)
        if arguments.get('workspace'):
            backend.workspace = arguments['workspace']
        if tool_name == 'frog_task_list':
            return backend.task_list(repo_ref=arguments.get('repo_ref'), workflow_status=arguments.get('workflow_status'),
                assigned_agent=arguments.get('assigned_agent'), include_done=True)
        if tool_name == 'frog_status':
            tasks = backend.task_list(repo_ref=arguments.get('repo_ref'), include_done=True)['tasks']
            from collections import Counter
            return {'ok': True, 'counts': dict(Counter(task['workflow_status'] for task in tasks)),
                    'task_count': len(tasks), 'source': 'frog-model'}
        if tool_name == 'frog_log_tail':
            rows = backend.event_rows()
            if arguments.get('repo_ref'):
                return {'ok': False, 'error': 'unsupported_filter', 'message': 'Model events do not expose a repository filter.'}
            return {'ok': True, 'events': rows[-int(arguments.get('limit', 20)):], 'source': 'frog-model'}
        if tool_name == 'frog_task_create':
            from types import SimpleNamespace
            defaults = dict(slug=arguments['slug'], title=arguments['title'], repo_ref=None,
                why=None, what=None, roi_note=None, assigned_agent=None, delegation_current=None,
                delegation_other=None, parent_task_slug=None, file=[], workflow_status='idea',
                git_status='not_started', priority='p3')
            defaults.update({key: value for key, value in arguments.items() if key != 'workspace'})
            if 'files' in defaults:
                defaults['file'] = defaults.pop('files')
            return backend.create(SimpleNamespace(**defaults))
        if tool_name == 'frog_repo_list':
            return {'ok':True,'repos':backend.repo_tree_snapshot()['repos']}
        if tool_name == 'frog_task_edit':
            return backend.task_edit(slug=arguments['slug'], **{k:v for k,v in arguments.items() if k not in ('slug','workspace')})
        if tool_name == 'frog_task_verify':
            return backend.verify(arguments['slug'],arguments.get('target','verify'))
        if tool_name in _MODEL_TASK_COMMANDS:
            return backend.dispatch(_model_task_args(tool_name, arguments))
        if tool_name == 'frog_provider_import':
            return backend.provider_sync_in(None,arguments['source'],arguments['items'])
        if tool_name == 'frog_provider_outbox':
            return backend.provider_outbox(None,arguments['source'])
        if tool_name in ('frog_lock_list','frog_lock_acquire','frog_lock_release','frog_lock_renew'):
            from types import SimpleNamespace
            defaults = dict(command='lock',lock_command=tool_name.removeprefix('frog_lock_'),
                repo_ref=None,file=[],force=False,pid=None,reason=None,eta_minutes=None,
                agent=None,lease_seconds=1800,status=None,include_inactive=False)
            defaults.update({k:v for k,v in arguments.items() if k != 'workspace'})
            if 'files' in defaults:
                defaults['file'] = defaults.pop('files')
            return backend.dispatch(SimpleNamespace(**defaults))
        from .model_client import ModelError
        raise ModelError('unsupported_operation', f'{tool_name} is not supported by the model contract; select legacy storage explicitly')
    db_path = _DB_OVERRIDE or (workspace["db"] if workspace else _default_db())

    def run(conn):
        if tool_name in ('frog_task_takeover', 'frog_task_takeovers'):
            return {'ok': False, 'error': f'{tool_name} requires the model backend'}
        if tool_name == 'frog_task_finish' and 'lease_id' in arguments:
            return {'ok': False, 'error': 'lease_id is model-only; legacy finish cannot consume it'}
        if tool_name == "frog_status":
            return store.status_summary(conn, repo_ref=arguments.get("repo_ref"))
        if tool_name == "frog_repo_list":
            return store.repo_list_with_activity(
                conn,
                include_third_party=bool(arguments.get("include_third_party", False)),
            )
        if tool_name == "frog_repo_info":
            return store.repo_info(conn, arguments["repo_ref"])
        if tool_name == "frog_repo_discover":
            root = arguments.get("root") or (
                workspace["root"] if workspace else str(store.workspace_root())
            )
            return store.discover_repos(
                conn, root=root, scan=bool(arguments.get("scan", True))
            )
        if tool_name == "frog_repo_targets":
            return store.repo_targets(conn, arguments["repo_ref"])
        if tool_name == "frog_unit_discover":
            return store.unit_discover(
                conn,
                repo_ref=arguments.get("repo_ref"),
                all_repos=bool(arguments.get("all_repos", False)),
            )
        if tool_name == "frog_unit_list":
            return store.unit_list(conn, repo_ref=arguments.get("repo_ref"))
        if tool_name == "frog_task_list":
            return store.task_list(
                conn,
                repo_ref=arguments.get("repo_ref"),
                workflow_status=arguments.get("workflow_status"),
                assigned_agent=arguments.get("assigned_agent"),
            )
        if tool_name == "frog_lock_list":
            return store.lock_list(
                conn,
                repo_ref=arguments.get("repo_ref"),
                include_inactive=bool(arguments.get("include_inactive", False)),
            )
        if tool_name == "frog_log_tail":
            return store.log_tail(
                conn,
                limit=int(arguments.get("limit", 20)),
                repo_ref=arguments.get("repo_ref"),
            )
        if tool_name == "frog_task_status":
            return store.task_set_status(
                conn,
                slug=arguments["slug"],
                workflow_status=arguments.get("workflow_status"),
                git_status=arguments.get("git_status"),
                note=arguments.get("note"),
            )
        if tool_name == "frog_task_claim":
            return store.task_claim(
                conn,
                slug=arguments["slug"],
                agent=arguments.get("agent", "unknown"),
                lock_kind=arguments.get("lock_kind", "edit"),
                files=arguments.get("files", []),
                force=bool(arguments.get("force", False)),
                allow_parallel=bool(arguments.get("allow_parallel", False)),
            )
        if tool_name == "frog_task_finish":
            return store.task_finish(
                conn,
                slug=arguments["slug"],
                agent=arguments.get("agent", "unknown"),
                verify=bool(arguments.get("verify", True)),
            )
        if tool_name == "frog_task_create":
            return store.create_task(
                conn,
                slug=arguments["slug"],
                repo_ref=arguments.get("repo_ref"),
                title=arguments["title"],
                why=arguments.get("why"),
                what_text=arguments.get("what"),
                roi_note=arguments.get("roi_note"),
                priority=arguments.get("priority", "p3"),
                workflow_status=arguments.get("workflow_status", "idea"),
                git_status=arguments.get("git_status", "not_started"),
                assigned_agent=arguments.get("assigned_agent"),
                delegation_current=None,
                delegation_other=None,
                parent_task_slug=arguments.get("parent_task_slug"),
                files=arguments.get("files", []),
            )
        if tool_name == "frog_task_edit":
            return store.task_edit(
                conn,
                arguments["slug"],
                repo_ref=arguments.get("repo_ref"),
                title=arguments.get("title"),
                why=arguments.get("why"),
                what_text=arguments.get("what"),
                roi_note=arguments.get("roi_note"),
                priority=arguments.get("priority"),
                actor=arguments.get("actor"),
            )
        if tool_name == "frog_task_dependency":
            return store.task_add_dependency(
                conn,
                arguments["slug"],
                arguments["depends_on"],
                arguments.get("relation", "depends_on"),
            )
        if tool_name == "frog_task_dependency_remove":
            return store.task_remove_dependency(
                conn, arguments["slug"], arguments["depends_on"]
            )
        if tool_name == "frog_task_conflict_remove":
            return store.task_remove_conflict(
                conn, arguments["slug"], arguments["conflicts_with"]
            )
        if tool_name == "frog_lock_acquire":
            return store.lock_acquire(
                conn,
                scope_key=arguments["scope_key"],
                repo_ref=arguments.get("repo_ref"),
                lock_kind=arguments["lock_kind"],
                files=arguments.get("files", []),
                agent=arguments.get("agent", "unknown"),
                pid=None,
                reason=arguments.get("reason"),
                lease_seconds=int(arguments.get("lease_seconds", 1800)),
                eta_minutes=arguments.get("eta_minutes"),
                force=bool(arguments.get("force", False)),
            )
        if tool_name == "frog_lock_release":
            return store.lock_release(
                conn,
                int(arguments["lock_id"]),
                force=bool(arguments.get("force", False)),
                agent=arguments.get("agent"),
                reason=arguments.get("reason"),
            )
        if tool_name == "frog_task_next":
            return store.task_next(
                conn,
                agent=arguments.get("agent", "unknown"),
                repo_ref=arguments.get("repo_ref"),
                limit=int(arguments.get("limit", 1)),
            )
        if tool_name == "frog_lock_audit":
            return store.lock_audit(
                conn,
                repo_ref=arguments.get("repo_ref"),
                agent=arguments.get("agent", "unknown"),
            )
        if tool_name == "frog_repo_affected":
            return store.repo_affected(
                conn,
                arguments["repo_ref"],
                since=arguments.get("since"),
            )
        if tool_name == "frog_workspace_list":
            return frog_config.list_workspaces()
        if tool_name == "__health":
            import datetime
            import sqlite3 as _sqlite3

            ts = datetime.datetime.now(datetime.UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            db_ok = False
            db_error = None
            try:
                _c = _sqlite3.connect(db_path, timeout=3)
                _c.execute("SELECT 1")
                _c.close()
                db_ok = True
            except Exception as _e:
                db_error = str(_e)
            result = {
                "ok": db_ok,
                "status": "ok" if db_ok else "degraded",
                "server": "frog",
                "version": SERVER_INFO["version"],
                "checks": {"db": {"ok": db_ok}},
                "ts": ts,
            }
            if db_error:
                result["checks"]["db"]["error"] = db_error
            return result
        return {"ok": False, "error": f"unsupported tool: {tool_name}"}

    return _with_conn(db_path, run)


def call_tool(
    tool_name: str, arguments: dict | None, *, config_path: str | None
) -> dict:
    args = {} if arguments is None else arguments
    try:
        validate_arguments(tool_name, args)
    except (TypeError, ValueError, AttributeError):
        return {'ok': False, 'error': 'invalid_arguments'}
    if not isinstance(args, dict):
        return {'ok': False, 'error': 'invalid_arguments'}
    workspace = _workspace(args.get("workspace"), config_path)
    if tool_name == "frog_workspace_list":
        return frog_config.list_workspaces(config_path)
    if _DB_OVERRIDE and not args.get("workspace"):
        return _call_local(tool_name, args, None)
    if workspace and workspace["host"].get("transport") != "local":
        if tool_name == "frog_repo_list":
            argv = ["repo", "list"]
            if args.get("include_third_party"):
                argv.append("--include-third-party")
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_repo_info":
            return _remote_dispatch(workspace, ["repo", "info", args["repo_ref"]])
        if tool_name == "frog_repo_discover":
            argv = ["repo", "discover"]
            if args.get("root"):
                argv.extend(["--root", args["root"]])
            if not args.get("scan", True):
                argv.append("--no-scan")
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_repo_targets":
            return _remote_dispatch(workspace, ["repo", "targets", args["repo_ref"]])
        if tool_name == "frog_unit_discover":
            argv = ["unit", "discover"]
            if args.get("repo_ref"):
                argv.extend(["--repo-ref", args["repo_ref"]])
            if args.get("all_repos"):
                argv.append("--all-repos")
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_unit_list":
            argv = ["unit", "list"]
            if args.get("repo_ref"):
                argv.extend(["--repo-ref", args["repo_ref"]])
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_task_list":
            argv = ["task", "list"]
            if args.get("repo_ref"):
                argv.extend(["--repo-ref", args["repo_ref"]])
            if args.get("workflow_status"):
                argv.extend(["--workflow-status", args["workflow_status"]])
            if args.get("assigned_agent"):
                argv.extend(["--assigned-agent", args["assigned_agent"]])
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_lock_list":
            argv = ["lock", "list"]
            if args.get("repo_ref"):
                argv.extend(["--repo-ref", args["repo_ref"]])
            if args.get("include_inactive"):
                argv.append("--include-inactive")
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_log_tail":
            argv = ["log", "--limit", str(int(args.get("limit", 20)))]
            if args.get("repo_ref"):
                argv.extend(["--repo-ref", args["repo_ref"]])
            return _remote_dispatch(workspace, argv)
        if tool_name == "frog_status":
            argv = ["status"]
            if args.get("repo_ref"):
                argv.extend(["--repo-ref", args["repo_ref"]])
            return _remote_dispatch(workspace, argv)
    try:
        return _call_local(tool_name, args, workspace)
    except Exception as _exc:
        import datetime as _dt

        _ts = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        _rec = {
            "ts": _ts,
            "level": "error",
            "logger": "mcp_server",
            "msg": str(_exc),
            "tool": tool_name,
        }
        sys.stderr.write(__import__("json").dumps(_rec) + "\n")
        sys.stderr.flush()
        raise


# ---------------------------------------------------------------------------
# Shared resource / prompt helpers (used by both serve() implementations)
# ---------------------------------------------------------------------------

_SRC_ROOT = "/data/src"


def _resource_specs() -> list[dict]:
    return [
        {
            "uri": "frog://board",
            "name": "frog board snapshot",
            "description": "Live task lifecycle columns + ready set + recent events.",
            "mimeType": "application/json",
        },
        {
            "uri": "frog://events",
            "name": "frog event tail",
            "description": "Recent task/lock coordination events.",
            "mimeType": "application/json",
        },
        {
            "uri": "frog://agents-md",
            "name": "AGENTS.md",
            "description": "Workspace agent instructions.",
            "mimeType": "text/markdown",
        },
        {
            "uri": "frog://agents-coop",
            "name": "agents-coop.md",
            "description": "Shared agent worklog.",
            "mimeType": "text/markdown",
        },
    ]


def _read_resource(uri: str, *, db_path: str | None = None) -> dict:
    from .model_backend import Backend, settings
    options = _MODEL_OPTIONS or settings(config_path=_CONFIG_PATH, legacy_db=_DB_OVERRIDE is not None or db_path is not None)
    if options['enabled'] and uri in ('frog://board','frog://events'):
        backend = Backend(options)
        value = backend.board_snapshot() if uri == 'frog://board' else backend.event_rows()[-30:]
        return {'mimeType':'application/json','text':json.dumps(value,indent=2)}
    db_path = db_path or _default_db()
    if uri == "frog://board":
        snap = _with_conn(db_path, lambda c: store.board_snapshot(c))
        return {"mimeType": "application/json", "text": json.dumps(snap, indent=2)}
    if uri == "frog://events":
        ev = _with_conn(db_path, lambda c: store.log_tail(c, limit=30, repo_ref=None))
        return {"mimeType": "application/json", "text": json.dumps(ev, indent=2)}
    if uri in ("frog://agents-md", "frog://agents-coop"):
        fn = "AGENTS.md" if uri.endswith("agents-md") else "agents-coop.md"
        fp = Path(_src_root()) / fn
        return {
            "mimeType": "text/markdown",
            "text": fp.read_text() if fp.is_file() else f"({fn} not present)",
        }
    raise KeyError(uri)


def _prompt_specs() -> list[dict]:
    return [
        {
            "name": "coordinate-before-edit",
            "description": "Frog coordination discipline before touching a repo.",
            "arguments": [
                {"name": "agent", "description": "Acting agent", "required": False}
            ],
        }
    ]


def _get_prompt(name: str, arguments: dict) -> dict:
    if name != "coordinate-before-edit":
        raise KeyError(name)
    agent = (arguments or {}).get("agent", "${FROG_AGENT:-$USER}")
    text = (
        "Before editing this frog-coordinated tree:\n"
        f"1. `frog board` then `frog task next --agent {agent}`.\n"
        f"2. `frog task claim <slug> --agent {agent}` (assigns + locks).\n"
        "3. `frog lock check --file <path>` before touching shared files.\n"
        f"4. When done: `frog task finish <slug> --agent {agent}`.\n"
        "Read the frog://board and frog://agents-md resources for context."
    )
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def _tool_result(payload: dict) -> dict:
    text = json.dumps(payload, indent=2, sort_keys=True)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": not payload.get("ok", True),
        "structuredContent": payload,
    }


# ---------------------------------------------------------------------------
# FastMCP serve (primary)
# ---------------------------------------------------------------------------


def _serve_fastmcp(*, config_path: str | None = None) -> int:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    fmcp = FastMCP("ragbaz-frog")

    # --- tools ---
    for spec in _tool_specs():
        tool_name = spec["name"]

        # Build a closure capturing tool_name.
        # FastMCP introspects function signatures; **kwargs breaks pydantic validation
        # when called with {}, and dynamic pydantic models break inspect.signature.
        # Solution: build a handler with explicit named Optional[Any] parameters
        # via exec() so FastMCP sees a real inspectable signature.
        def _make_handler(name, props: dict):
            from typing import Any, Optional

            param_names = list(props.keys())
            if param_names:
                params_sig = ", ".join(
                    f"{p}: Optional[Any] = None" for p in param_names
                )
                params_collect = (
                    "{" + ", ".join(f'"{p}": {p}' for p in param_names) + "}"
                )
                src_code = (
                    f"async def handler({params_sig}) -> str:\n"
                    f"    args = {{k: v for k, v in {params_collect}.items() if v is not None}}\n"
                    f"    result = _call_tool(name, args, config_path=_cfg)\n"
                    f"    return _json.dumps(result, indent=2, sort_keys=True)\n"
                )
            else:
                src_code = (
                    "async def handler() -> str:\n"
                    "    result = _call_tool(name, {}, config_path=_cfg)\n"
                    "    return _json.dumps(result, indent=2, sort_keys=True)\n"
                )
            ns = {
                "name": name,
                "_cfg": config_path,
                "_call_tool": call_tool,
                "_json": json,
                "Optional": Optional,
                "Any": Any,
            }
            exec(src_code, ns)
            fn = ns["handler"]
            fn.__name__ = name
            return fn

        _props = spec.get("inputSchema", {}).get("properties", {})
        fmcp.add_tool(
            _make_handler(tool_name, _props),
            name=tool_name,
            description=spec["description"],
            annotations=ToolAnnotations(**spec['annotations']),
        )
        # FastMCP's dynamic Optional[Any] signatures otherwise replace the wire
        # schema with permissive nullable fields. Dispatch validates shared
        # arguments too, so SDK and dependency-free transports stay equivalent.
        registered = fmcp._tool_manager.get_tool(tool_name)
        registered.parameters = spec['inputSchema']

    # --- resources ---
    @fmcp.resource("frog://board")
    def board_resource() -> str:
        snap = _with_conn(_default_db(), lambda c: store.board_snapshot(c))
        return json.dumps(snap, indent=2)

    @fmcp.resource("frog://events")
    def events_resource() -> str:
        ev = _with_conn(
            _default_db(), lambda c: store.log_tail(c, limit=30, repo_ref=None)
        )
        return json.dumps(ev, indent=2)

    @fmcp.resource("frog://agents-md")
    def agents_md_resource() -> str:
        fp = Path(_src_root()) / "AGENTS.md"
        return fp.read_text() if fp.is_file() else "(AGENTS.md not present)"

    @fmcp.resource("frog://agents-coop")
    def agents_coop_resource() -> str:
        fp = Path(_src_root()) / "agents-coop.md"
        return fp.read_text() if fp.is_file() else "(agents-coop.md not present)"

    # --- prompt ---
    @fmcp.prompt("coordinate-before-edit")
    def coordinate_prompt(agent: str = "${FROG_AGENT:-$USER}") -> str:
        return (
            "Before editing this frog-coordinated tree:\n"
            f"1. `frog board` then `frog task next --agent {agent}`.\n"
            f"2. `frog task claim <slug> --agent {agent}` (assigns + locks).\n"
            "3. `frog lock check --file <path>` before touching shared files.\n"
            f"4. When done: `frog task finish <slug> --agent {agent}`.\n"
            "Read the frog://board and frog://agents-md resources for context."
        )

    fmcp.run(transport="stdio")
    return 0


# ---------------------------------------------------------------------------
# Legacy hand-rolled JSON-RPC serve (fallback if FastMCP unavailable)
# ---------------------------------------------------------------------------


def _read_message() -> dict | list | None:
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if line:
            return json.loads(line.decode("utf-8"))


def _write_message(payload: dict | list) -> None:
    blob = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    sys.stdout.write(blob + "\n")
    sys.stdout.flush()


def _response(message_id, result=None, error=None) -> dict:
    payload = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result or {}
    return payload


def _error(message_id, code: int, message: str, data=None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return _response(message_id, error=error)


def _negotiate_protocol_version(message: dict) -> str:
    params = message.get("params") or {}
    requested = params.get("protocolVersion")
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def _handle_message(
    message: dict, *, config_path: str | None = None
) -> dict | str | None:
    if not isinstance(message, dict):
        return _error(None, -32600, "invalid request")
    message_id = message.get("id")
    method = message.get("method")
    _log("debug", "received", method=method, id=message_id)
    try:
        method = message.get("method")
        if method == "initialize":
            return _response(
                message_id,
                {
                    "protocolVersion": _negotiate_protocol_version(message),
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": SERVER_INFO,
                },
            )
        if method == "notifications/initialized":
            return None
        if method == "ping":
            return _response(message_id, {})
        if method == "tools/list":
            return _response(message_id, {"tools": _tool_specs()})
        if method == "tools/call":
            params = message.get("params", {})
            name = params.get("name")
            arguments = params.get("arguments") or {}
            result = call_tool(name, arguments, config_path=config_path)
            return _response(message_id, _tool_result(result))
        if method == "resources/list":
            return _response(message_id, {"resources": _resource_specs()})
        if method == "resources/read":
            uri = (message.get("params") or {}).get("uri", "")
            try:
                body = _read_resource(uri)
                return _response(message_id, {"contents": [{"uri": uri, **body}]})
            except KeyError:
                return _error(message_id, -32602, f"unknown resource: {uri}")
        if method == "prompts/list":
            return _response(message_id, {"prompts": _prompt_specs()})
        if method == "prompts/get":
            params = message.get("params") or {}
            try:
                return _response(
                    message_id,
                    _get_prompt(params.get("name"), params.get("arguments") or {}),
                )
            except KeyError:
                return _error(message_id, -32602, "unknown prompt")
        if method == "exit":
            return "exit"
        if "id" in message:
            return _error(message_id, -32601, f"method not found: {method}")
        return None
    except Exception as exc:
        _log("error", "request failed", method=method, id=message_id, error=str(exc))
        if "id" in message:
            return _error(message_id, -32603, "internal error", {"detail": str(exc)})
        return None


def _serve_legacy(*, config_path: str | None = None) -> int:
    while True:
        try:
            message = _read_message()
        except json.JSONDecodeError as exc:
            _log("warn", "parse error", error=str(exc))
            _write_message(_error(None, -32700, "parse error", {"detail": str(exc)}))
            continue
        if message is None:
            return 0
        if isinstance(message, list):
            responses = []
            for item in message:
                response = _handle_message(item, config_path=config_path)
                if response == "exit":
                    if responses:
                        _write_message(responses)
                    return 0
                if response is not None:
                    responses.append(response)
            if responses:
                _write_message(responses)
            continue
        response = _handle_message(message, config_path=config_path)
        if response == "exit":
            return 0
        if response is not None:
            _write_message(response)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def serve(*, config_path: str | None = None, db_path: str | None = None) -> int:
    global _DB_OVERRIDE, _CONFIG_PATH
    _DB_OVERRIDE, _CONFIG_PATH = db_path, config_path
    try:
        return _serve_fastmcp(config_path=config_path)
    except ImportError:
        _log("warn", "FastMCP not available, falling back to legacy JSON-RPC server")
        return _serve_legacy(config_path=config_path)
