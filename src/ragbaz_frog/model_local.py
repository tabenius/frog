"""Box-local repository projection for the model backend.

The model server knows repositories only by box-independent keys
(`git:<sha256(origin url)>`, `.frogid`); it never stores local paths, targets
or artifacts. Those are facts about *this* box's checkouts, so the model
backend derives them here on demand:

- `whereis` matches model repo keys against keys computed from git checkouts
  under the current workspace root (the same `compute_repo_key` legacy used);
- repo scan/targets/doctor/artifacts/artifact-stale and unit discover/list run
  the unchanged legacy detectors against a throwaway SQLite projection that
  holds only the resolved repo. Nothing is persisted and the archived legacy
  store is never opened.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile

from . import config, store

SKIP_DIRS = {'node_modules', 'target', 'dist', 'build', '.venv', 'venv', '__pycache__', 'worktrees'}
MAX_DEPTH = 4


def local_root(config_path=None):
    override = os.environ.get('RAGBAZ_SRC_ROOT')
    if override:
        return Path(override).expanduser().resolve()
    try:
        workspace = config.resolve_workspace(None, config_path)
    except (OSError, KeyError, ValueError):
        workspace = None
    root = workspace and workspace.get('root')
    return Path(root).expanduser().resolve() if root else Path(config.infer_local_root())


def git_checkouts(root, max_depth=MAX_DEPTH):
    """Top-level git checkouts under root; does not descend into a checkout."""
    found = []
    root = Path(root)
    for current, dirs, files in os.walk(root):
        here = Path(current)
        if (here / '.git').exists():
            found.append(here)
            dirs[:] = []
            continue
        depth = len(here.relative_to(root).parts)
        dirs[:] = [] if depth >= max_depth else sorted(
            d for d in dirs if not d.startswith('.') and d not in SKIP_DIRS)
    return found


class LocalRepos:
    def __init__(self, model_repos, root):
        self.root = Path(root)
        self.model = {r['repo_key']: r for r in model_repos}
        self._keys = {}

    def key(self, path):
        if path not in self._keys:
            self._keys[path] = store.compute_repo_key(str(path))
        return self._keys[path]

    def model_repo(self, ref):
        if ref in self.model:
            return self.model[ref]
        named = [r for r in self.model.values() if r['name'] == ref]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise ValueError(f'repo name {ref!r} is ambiguous; use its repo key')
        path = Path(ref).expanduser()
        if path.is_dir():
            return self.model.get(self.key(path.resolve()))
        return None

    def path_for(self, repo):
        """Local checkout for a model repo: same-named dirs first, then a full scan."""
        checkouts = git_checkouts(self.root)
        named = [p for p in checkouts if p.name == repo['name']]
        for path in named + [p for p in checkouts if p not in named]:
            if self.key(path) == repo['repo_key']:
                return path
        return None

    def resolve(self, ref):
        """(model repo, local path or None), or (None, None) when the model lacks it."""
        if ref is None:
            cwd = Path.cwd().resolve()
            for parent in (cwd, *cwd.parents):
                if (parent / '.git').exists():
                    repo = self.model.get(self.key(parent))
                    return (repo, parent) if repo else (None, None)
            return None, None
        repo = self.model_repo(ref)
        if repo is None:
            return None, None
        path = Path(ref).expanduser().resolve() if Path(ref).expanduser().is_dir() else self.path_for(repo)
        return repo, path


@contextmanager
def projection(repos):
    """Throwaway legacy-schema DB registering only `repos` [(model repo, path)]."""
    with tempfile.TemporaryDirectory(prefix='frog-model-local-') as directory:
        db = str(Path(directory) / 'projection.db')
        store.migrate(db)
        conn = store.connect_local(db)
        try:
            for repo, path in repos:
                store.register_repo(conn, repo_path=str(path), name=repo['name'], kind=None,
                                    status='active', third_party=False, notes='model projection')
            conn.commit()
            yield conn
        finally:
            conn.close()


def annotate(payload, repo, path):
    payload = dict(payload)
    payload['repo_key'] = repo['repo_key']
    payload['local_path'] = str(path)
    payload['source'] = 'model+local-projection'
    return payload


ACTIONS = {
    'scan': store.repo_scan, 'detect': store.repo_scan,
    'targets': store.repo_targets, 'doctor': store.repo_doctor,
    'artifacts': store.repo_artifacts, 'artifact-stale': store.repo_artifacts_stale,
}


def _missing(ref, repo):
    if repo is None:
        return {'ok': False, 'error': f'repo not in the model workspace: {ref or "(cwd)"}'}
    return {'ok': False, 'repo_key': repo['repo_key'],
            'error': f"no local checkout of {repo['name']} ({repo['repo_key']}) on this box"}


def whereis(local, ref):
    repo, path = local.resolve(ref)
    if path is None:
        return _missing(ref, repo)
    return {'ok': True, 'repo_key': repo['repo_key'], 'name': repo['name'],
            'local_path': str(path), 'path': str(path), 'source': 'model+local-projection'}


def repo_action(local, ref, action):
    repo, path = local.resolve(ref)
    if path is None:
        return _missing(ref, repo)
    with projection([(repo, path)]) as conn:
        if action not in ('scan', 'detect'):
            store.repo_scan(conn, str(path))
        return annotate(ACTIONS[action](conn, str(path)), repo, path)


def units(local, ref, *, all_repos=False):
    if all_repos:
        pairs = [(r, local.path_for(r)) for r in local.model.values()]
        pairs = [(r, p) for r, p in pairs if p is not None]
    else:
        repo, path = local.resolve(ref)
        if path is None:
            return _missing(ref, repo)
        pairs = [(repo, path)]
    with projection(pairs) as conn:
        for _, path in pairs:
            store.unit_discover(conn, repo_ref=str(path))
        payload = store.unit_list(conn, repo_ref=None if all_repos else str(pairs[0][1]))
    payload = dict(payload, source='model+local-projection')
    if not all_repos:
        payload = annotate(payload, *pairs[0])
    return payload
