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

from app.services import config_store as config, scan_history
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
