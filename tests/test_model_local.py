import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import _util  # noqa: F401  (hermetic FROG_HOME, src on sys.path)
from ragbaz_frog import model_backend, model_local, store


def checkout(root, name, url, cargo=True):
    path = Path(root) / name
    path.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'remote', 'add', 'origin', url], check=True)
    if cargo:
        (path / 'Cargo.toml').write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\n')
    return path


class ModelLocalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.alpha = checkout(self.root / 'vendors', 'alpha', 'https://example.invalid/alpha')
        # Same directory name, different origin: must not be confused with alpha.
        self.decoy = checkout(self.root / 'forks', 'alpha', 'https://example.invalid/fork-of-alpha')
        checkout(self.root / 'node_modules', 'beta', 'https://example.invalid/beta')
        self.alpha_key = store.compute_repo_key(str(self.alpha))
        self.model = [{'repo_key': self.alpha_key, 'name': 'alpha'},
                      {'repo_key': 'git:0000000000000000', 'name': 'elsewhere'}]
        self.local = model_local.LocalRepos(self.model, self.root)

    def test_checkout_scan_skips_build_dirs_and_nested_trees(self):
        found = model_local.git_checkouts(self.root)
        self.assertIn(self.alpha, found)
        self.assertFalse(any('node_modules' in p.parts for p in found))

    def test_whereis_matches_key_not_directory_name(self):
        for ref in ('alpha', self.alpha_key):
            result = model_local.whereis(self.local, ref)
            self.assertTrue(result['ok'])
            self.assertEqual(Path(result['local_path']), self.alpha)

    def test_whereis_distinguishes_unknown_and_absent(self):
        self.assertIn('not in the model workspace', model_local.whereis(self.local, 'nope')['error'])
        absent = model_local.whereis(self.local, 'elsewhere')
        self.assertFalse(absent['ok'])
        self.assertIn('no local checkout', absent['error'])

    def test_artifacts_use_legacy_cargo_rule_without_persisting(self):
        (self.alpha / 'target').mkdir()
        result = model_local.repo_action(self.local, 'alpha', 'artifacts')
        self.assertTrue(result['ok'])
        self.assertEqual(result['source'], 'model+local-projection')
        self.assertIn(str(self.alpha / 'target'), {a['path_hint'] for a in result['artifacts']})
        self.assertTrue(all(a['exists'] for a in result['artifacts']))
        self.assertFalse(any(self.root.rglob('*.db')))

    def test_stale_and_targets(self):
        stale = model_local.repo_action(self.local, 'alpha', 'artifact-stale')
        self.assertTrue(stale['ok'])
        self.assertTrue(stale['artifacts'] and all(a['stale'] for a in stale['artifacts']))
        targets = model_local.repo_action(self.local, self.alpha_key, 'targets')
        self.assertIn('build', {t['target_kind'] for t in targets['targets']})

    def test_units_for_one_and_all_repos(self):
        one = model_local.units(self.local, 'alpha')
        self.assertTrue(one['ok'])
        self.assertEqual(one['repo_key'], self.alpha_key)
        self.assertTrue(one['units'])
        every = model_local.units(self.local, None, all_repos=True)
        self.assertEqual({Path(u['repo_path']) for u in every['units']}, {self.alpha})

    def test_backend_dispatch_routes_repo_operations(self):
        backend = object.__new__(model_backend.Backend)
        backend.workspace = 'alpha'
        backend.config_path = None
        backend.client = Mock()
        backend.client.repositories.return_value = [{'id': self.alpha_key, 'title': 'alpha'}]
        with patch.dict(os.environ, {'RAGBAZ_SRC_ROOT': str(self.root)}):
            where = backend.dispatch(SimpleNamespace(command='whereis', repo_key='alpha'))
            self.assertEqual(Path(where['local_path']), self.alpha)
            arts = backend.dispatch(SimpleNamespace(command='repo', repo_command='artifacts', repo_ref='alpha'))
            self.assertTrue(arts['ok'])
            units = backend.dispatch(SimpleNamespace(command='unit', unit_command='list', repo_ref='alpha'))
            self.assertTrue(units['ok'])
        with self.assertRaises(model_backend.ModelError):
            backend.dispatch(SimpleNamespace(command='repo', repo_command='build', repo_ref='alpha'))


if __name__ == '__main__':
    unittest.main()
