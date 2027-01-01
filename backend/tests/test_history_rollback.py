"""Compatibility with the updater and JSON-only builds already deployed."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from app.services import config_store as config, movie_store, scan_history
from app.services.media_servers import scan_scope
from docker_updater import Updater


def interrupt_merge(folder, phase):
    config._DATA_DIR = folder
    config._cache = {}
    publish = config._publish_manifest

    def interrupt(key, data):
        if phase == 'after':
            publish(key, data)
        os.kill(os.getpid(), signal.SIGKILL)

    with patch.object(config, '_publish_manifest', interrupt):
        config.recover_scans()


class HistoryRollbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, _DATA_DIR=str(self.root), _cache=None,
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _fernet=Fernet(Fernet.generate_key()), _episode_views={}))
        self.enterContext(patch('docker_updater.DATA_FILES', (
            'config.enc', '.config.key', 'last_scan.json', 'last_tv_scan.json', 'scan_history.json')))
        self.updater = SimpleNamespace(data=self.root)
        self.backup = self.root / 'backup'
        self.scope = 'a' * 64
        self.addCleanup(scan_scope.reset, scan_scope.set(self.scope))
        self.key = 'scan_history_' + self.scope
        self.path = self.root / (self.key + '.json')
        config.save({'preferences': {}})
        self.a = self.entry(1)
        self.b = self.entry(2)
        config._sidecar_write(self.key, [self.a])
        Updater.backup(self.updater, self.backup)

    @staticmethod
    def entry(n):
        return dict(id=f'{n:032x}', timestamp=f'2026-01-01T10:{n:02d}:00+00:00',
                    mediaType='movie', provider='tmdb', libraries=['Movies'], missing=1,
                    gaps=[dict(tmdbId=n, title=f'Movie {n}')])

    def restart(self):
        config._cache = None
        config._episode_views.clear()
        config.recover_storage()

    def assert_history(self, *expected):
        entries = scan_history.load(include_gaps=True)
        self.assertEqual([dict(item, gaps=list(item['gaps'])) for item in entries], list(expected))

    def test_deployed_updater_preserves_history_on_rollback_and_retry(self):
        self.restart()
        self.assert_history(self.a)
        Updater.restore(self.updater, self.backup)
        # The old build reads and prepends to JSON only.
        original = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else []
        self.assertEqual(original, [self.a])
        config._sidecar_write(self.key, [self.b, *original])
        self.restart()
        self.assert_history(self.b, self.a)
        self.restart()
        self.assert_history(self.b, self.a)
        self.assertFalse(self.path.exists())

    def test_retry_recovers_disjoint_history_left_by_a_previous_upgrade(self):
        self.restart()
        Updater.restore(self.updater, self.backup)
        config._sidecar_write(self.key, [self.b])
        self.restart()
        self.assert_history(self.b, self.a)
        self.restart()
        self.assert_history(self.b, self.a)

    def test_worker_restarts_keep_original_until_upgrade_confirmation(self):
        original = self.path.read_bytes()
        with patch.dict(os.environ, GAPS_UPDATES_DIR=str(self.root / 'updates')):
            status = self.root / 'updates' / 'status.json'
            status.parent.mkdir()
            for state in ('restarting', 'checking', 'rolling-back', 'checking'):
                status.write_text(json.dumps({'state': state}), encoding='utf-8')
                self.restart()
                self.assert_history(self.a)
                self.assertEqual(self.path.read_bytes(), original)
            status.write_text('{"state":"done"}', encoding='utf-8')
            self.restart()
            self.assert_history(self.a)
            self.assertFalse(self.path.exists())

    def test_failed_upgrade_check_leaves_json_intact(self):
        original = self.path.read_bytes()
        with patch.object(config.exclusion_store, 'migrate', side_effect=OSError('unavailable')):
            with self.assertLogs(config.logger, level='WARNING'):
                self.restart()
        self.assert_history(self.a)
        self.assertEqual(self.path.read_bytes(), original)

    def test_scopes_are_independent_and_existing_snapshots_are_reused(self):
        other = 'b' * 64
        unrelated = dict(self.a, libraries=['Other'])
        config._sidecar_write('scan_history_' + other, [unrelated])
        self.restart()
        snapshot = scan_history.get_by_id(self.a['id'])['gaps'].path
        config._sidecar_write(self.key, [self.b, self.b, self.a])
        self.restart()
        self.restart()
        self.assert_history(self.b, self.a)
        self.assertEqual(scan_history.get_by_id(self.a['id'])['gaps'].path, snapshot)
        self.assertEqual(len(list((self.root / 'history').glob('scan_history_*.sqlite3'))), 3)
        token = scan_scope.set(other)
        try:
            self.assert_history(unrelated)
        finally:
            scan_scope.reset(token)

    def test_merge_keeps_newest_fifty_distinct_scans_across_time_zones(self):
        entries = [self.entry(i) for i in range(1, 52)]
        config._sidecar_write(self.key, entries[48::-1])
        self.restart()
        newest = dict(entries[-1], timestamp='2026-01-01T06:51:00-04:00')
        config._sidecar_write(self.key, [newest, entries[-2], entries[1]])
        self.restart()
        self.restart()
        self.assert_history(newest, *entries[-2:0:-1])
        self.assertFalse(self.path.exists())

    def test_unscoped_history_also_merges_after_restore(self):
        scan_scope.set(None)
        config._sidecar_write('scan_history', [self.a])
        self.restart()
        config._sidecar_write('scan_history', [self.b, self.a])
        self.restart()
        self.assert_history(self.b, self.a)
        self.assertFalse((self.root / 'scan_history.json').exists())

    @unittest.skipUnless(hasattr(signal, 'SIGKILL'), 'Linux container interruption')
    def test_kill_before_and_after_catalog_commit(self):
        self.restart()
        config._sidecar_write(self.key, [self.b, self.a])
        original = self.path.read_bytes()
        for phase in ('before', 'after'):
            child = subprocess.run([
                sys.executable, '-c',
                'import runpy,sys; runpy.run_path(sys.argv[1])["interrupt_merge"](*sys.argv[2:])',
                os.path.abspath(__file__), str(self.root), phase,
            ], timeout=30, env={**os.environ, 'PYTHONPATH': os.pathsep.join(sys.path)})
            self.assertEqual(child.returncode, -signal.SIGKILL)
            self.assertEqual(self.path.read_bytes(), original)
        self.restart()
        self.restart()
        self.assert_history(self.b, self.a)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list((self.root / 'history').glob('scan_history_*.sqlite3'))), 2)
        self.assertFalse(list((self.root / 'history').glob('*.pending')))

    def test_disk_full_during_retry_does_not_retire_new_json(self):
        self.restart()
        config._sidecar_write(self.key, [self.b])
        original = self.path.read_bytes()
        with patch.object(config, '_publish_manifest', side_effect=OSError('disk full')):
            with self.assertLogs(config.logger, level='WARNING'):
                self.restart()
        self.assert_history(self.a)
        self.assertEqual(self.path.read_bytes(), original)
        self.restart()
        self.assert_history(self.b, self.a)
        self.assertFalse(self.path.exists())

    def test_changed_json_is_not_deleted_after_verification(self):
        self.restart()
        verify = config._verified_result

        def replace(*args, **kwargs):
            valid = verify(*args, **kwargs)
            config._sidecar_write(self.key, [self.b])
            return valid

        with patch.object(config, '_verified_result', replace):
            with self.assertLogs(config.logger, level='WARNING'):
                self.restart()
        self.assertTrue(self.path.exists())
        self.restart()
        self.assert_history(self.b, self.a)

    def test_readable_but_incomplete_publication_cannot_authorize_cleanup(self):
        self.restart()
        config._sidecar_write(self.key, [self.b, self.a])
        with patch.object(config.movie_store, 'publish', return_value=None):
            self.restart()
        self.assertTrue(self.path.exists())
        self.restart()
        self.assert_history(self.b, self.a)

    def test_same_id_with_different_rows_keeps_original_and_imports_new_ids(self):
        self.restart()
        config._sidecar_write(self.key, [self.b, dict(self.a, gaps=[dict(tmdbId=99)])])
        original = self.path.read_bytes()
        with self.assertLogs(config.logger, level='WARNING'):
            self.restart()
        self.assert_history(self.b, self.a)
        self.assertEqual(self.path.read_bytes(), original)

    def test_missing_snapshot_blocks_retirement_until_repaired(self):
        self.restart()
        snapshot = scan_history.get_by_id(self.a['id'])['gaps'].path
        offline = snapshot.rename(self.root / 'unavailable')
        config._sidecar_write(self.key, [self.b])
        with self.assertLogs(config.movie_store.logger, level='WARNING'):
            self.restart()
        self.assertTrue(self.path.exists())
        offline.rename(snapshot)
        self.restart()
        self.assert_history(self.b, self.a)

    def test_scoped_movie_and_tv_scans_during_upgrade_then_json_retry(self):
        keys = ['last_scan', 'last_tv_scan_tvdb', 'last_tv_scan_tmdb']

        def result(key, n, rows=list):
            provider = 'tvdb' if key.endswith('tvdb') else 'tmdb'
            return dict(completed_at=self.entry(n)['timestamp'], provider=provider,
                        gaps=rows([dict(title=str(n))]), owned_keys=rows([str(n)]))

        for key in keys:
            config._sidecar_write(key + '_' + self.scope, result(key, 1))
        self.restart()
        for key in keys:
            config.put(key, result(key, 2, movie_store.Rows))
        Updater.restore(self.updater, self.backup)
        for key in keys:
            name = key + '_' + self.scope
            self.assertEqual(config._sidecar_get(name, None), result(key, 1))
            config._sidecar_write(name, result(key, 3))
        self.restart()
        self.restart()
        for key in keys:
            self.assertEqual(config.get(key), result(key, 3))
            self.assertFalse((self.root / (key + '_' + self.scope + '.json')).exists())

    def test_mixed_episode_map_compares_completion_for_each_server(self):
        key = 'tv_completeness_results'
        other = 'b' * 64

        def result(n, rows=list):
            return dict(completedAt=self.entry(n)['timestamp'], shows=rows([dict(id=n)]),
                        uncheckedDetails=rows([dict(title=str(n))]))

        config._sidecar_write(key, {self.scope: result(1), other: result(1)})
        self.restart()
        config.put(key + '_' + other, result(3, movie_store.Rows))
        Updater.restore(self.updater, self.backup)
        self.assertEqual(config._sidecar_get(key, None), {self.scope: result(1), other: result(1)})
        config._sidecar_write(key, {self.scope: result(2), other: result(1)})
        self.restart()
        self.restart()
        self.assertEqual(config.get(key + '_' + self.scope), result(2))
        self.assertEqual(config.get(key + '_' + other), result(3))
        self.assertFalse((self.root / (key + '.json')).exists())

    def test_restored_global_movie_does_not_replace_a_newer_result(self):
        scan_scope.set(None)
        key = 'last_scan'
        original = dict(completed_at=self.a['timestamp'], gaps=self.a['gaps'])
        config._sidecar_write(key, original)
        self.restart()
        replacement = dict(completed_at=self.b['timestamp'], gaps=movie_store.Rows(self.b['gaps']))
        config.put(key, replacement)
        self.restart()
        self.assertEqual(config.get(key), replacement)
        self.assertFalse((self.root / 'last_scan.json').exists())

    def test_same_time_but_divergent_results_keep_both_copies(self):
        key = 'last_scan_' + self.scope
        config.put(key, dict(completed_at=self.a['timestamp'], gaps=movie_store.Rows(self.a['gaps'])))
        config._sidecar_write(key, dict(completed_at=self.a['timestamp'], gaps=self.b['gaps']))
        self.restart()
        self.restart()
        self.assertEqual(config.get(key)['gaps'], self.a['gaps'])
        self.assertEqual(config._sidecar_get(key, {})['gaps'], self.b['gaps'])

    def test_live_episode_scan_cannot_discard_another_servers_pending_update(self):
        key = 'tv_completeness_results'
        other = 'b' * 64
        dated = dict(completedAt=self.a['timestamp'], shows=movie_store.Rows([dict(id=1)]))
        config.put(key + '_' + other, dated)
        config._sidecar_write(key, {other: dict(completedAt=self.b['timestamp'], shows=[dict(id=2)])})
        config.put(key + '_' + self.scope, dated)
        self.assertTrue((self.root / (key + '.json')).exists())
        config.recover_scans()
        self.assertEqual(config.get(key + '_' + other)['shows'], [dict(id=2)])
        self.assertFalse((self.root / (key + '.json')).exists())
