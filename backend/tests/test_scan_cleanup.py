import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import config_store, movie_store


class ScanCleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config_store, '_DATA_DIR', str(self.root)))
        self.scope = 'a' * 64
        self.key = 'last_scan_' + self.scope

    def test_scoped_cleanup_requires_readable_rows_and_matching_mirror(self):
        old = self.root / (self.key + '.json')
        other = self.root / ('last_scan_' + 'b' * 64 + '.json')
        for path in (old, other):
            path.write_text('{"gaps":[]}')
        with patch.object(config_store, '_retire_result'):
            config_store.put(self.key, dict(gaps=movie_store.Rows([1])))
        mirror = self.root / (self.key + '.v1.mirror.json')
        saved = mirror.read_bytes()
        mirror.write_text('{}')
        config_store.recover_scans()
        self.assertTrue(old.exists())
        mirror.write_bytes(saved)
        with patch.object(movie_store.Rows, 'iter_records', side_effect=OSError('unreadable')):
            config_store.recover_scans()
        self.assertTrue(old.exists())
        config_store.recover_scans()
        self.assertFalse(old.exists())
        self.assertTrue(other.exists())
        self.assertEqual(list(config_store.get(self.key)['gaps']), [1])

    def test_shared_tv_waits_for_both_providers_in_same_scope(self):
        old = self.root / ('last_tv_scan_' + self.scope + '.json')
        old.write_text('{"gaps":[]}')
        for provider in ('tmdb', 'tvdb'):
            config_store.put('last_tv_scan_' + provider + '_' + self.scope,
                             dict(provider=provider, gaps=movie_store.Rows([1])))
            self.assertEqual(old.exists(), provider == 'tmdb')

    def test_episode_map_requires_every_server_and_valid_end_of_document(self):
        old = self.root / 'tv_completeness_results.json'
        scopes = [self.scope, 'b' * 64]
        source = json.dumps({k: dict(shows=[dict(name='Test', seasons=[1, 2])] * 2000) for k in scopes})
        old.write_text(source)
        config_store.put('tv_completeness_results_' + scopes[0], dict(shows=movie_store.Rows([1])))
        self.assertTrue(old.exists())
        old.write_text(source + '!')
        config_store.put('tv_completeness_results_' + scopes[1], dict(shows=movie_store.Rows([2])))
        self.assertTrue(old.exists())
        old.write_text(source)
        config_store.recover_scans()
        self.assertFalse(old.exists())

    def test_retired_file_lives_until_last_iterator_closes(self):
        config_store.put(self.key, dict(gaps=movie_store.Rows(range(1000))))
        rows = config_store.get(self.key)['gaps']
        path = rows.path
        left = rows.iter_records(export=True)
        right = iter(rows)
        self.assertEqual(next(left), 0)
        self.assertEqual(next(right), 0)
        del rows
        for i in range(3):
            config_store.put(self.key, dict(gaps=movie_store.Rows([i])))
        self.assertTrue(path.exists())
        left.close()
        self.assertTrue(path.exists())
        self.assertEqual(list(right), list(range(1, 1000)))
        self.assertFalse(path.exists())
        self.assertEqual(list(config_store.get(self.key)['gaps']), [2])

    def test_republished_and_verified_rows_do_not_expire(self):
        config_store.put(self.key, dict(gaps=movie_store.Rows([1])))
        old = config_store.get(self.key)
        path = old['gaps'].path
        config_store.put(self.key, dict(gaps=movie_store.Rows([2])))
        config_store.put(self.key, dict(gaps=movie_store.Rows([3]), last_verified=old))
        del old
        self.assertTrue(path.exists())
        self.assertEqual(list(config_store.get(self.key)['last_verified']['gaps']), [1])
        config_store.put(self.key, dict(gaps=movie_store.Rows([4])))
        self.assertFalse(path.exists())

    def test_retirement_does_not_remove_replacement_file(self):
        config_store.put(self.key, dict(gaps=movie_store.Rows([1])))
        rows = config_store.get(self.key)['gaps']
        path = rows.path
        config_store.put(self.key, dict(gaps=movie_store.Rows([2])))
        path.rename(self.root / 'moved.sqlite3')
        path.write_bytes(b'other')
        del rows
        self.assertEqual(path.read_bytes(), b'other')

    def test_inventory_excludes_settings_manifests_caches_and_unknown_names(self):
        expected = {
            'last_scan': 'result', self.key: 'result',
            'last_tv_scan_tmdb': 'result', 'last_tv_scan_tvdb_' + self.scope: 'result',
            'tv_completeness_results_' + self.scope: 'result',
            'last_tv_scan': 'shared_tv', 'last_tv_scan_' + self.scope: 'shared_tv',
            'tv_completeness_results': 'shared_episodes',
            'scan_history': 'history', 'scan_history_' + self.scope: 'history',
            'audio_scan_result_' + 'b' * 32: 'audio',
        }
        protected = ['last_scan_foo', 'last_scan.v1', 'last_scan.v1.mirror', 'audio_scan_profiles',
                     'scan_history.v1', 'audio_scan_result_unknown', 'last_tv_scan_xyz',
                     'tmdb_cache', 'tvdb_cache', 'tmdb_external_ids', 'schedule_run_history',
                     'ignored_movies', 'user', 'tv_completeness_exclusions']
        for key in [*expected, *protected]:
            (self.root / (key + '.json')).write_text('{}')
        before = set(self.root.iterdir())
        self.assertEqual({p.stem: k for p, k in config_store._legacy_documents(self.root)}, expected)
        self.assertEqual(set(self.root.iterdir()), before)
