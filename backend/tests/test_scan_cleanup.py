import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import audio_store, config_store, movie_store


def interrupt_cleanup(folder, target, phase):
    config_store._DATA_DIR = folder
    config_store._cache = {}  # No exclusion token from a different data directory.
    root = Path(folder)
    pid = 'b' * 32
    scope = 'a' * 64
    key = 'last_scan_' + scope
    if target == 'result':
        config_store.put(key, dict(gaps=[1]))
        victim = root / (key + '.json')
    elif target == 'history':
        victim = root / 'scan_history.json'
        victim.write_text('[{"id":"archive","gaps":[{"tmdbId":1}]}]')
    elif target == 'audio':
        victim = root / ('audio_scan_result_' + pid + '.json')
        victim.write_text('{"rows":[]}')
        with audio_store.build(scope, pid) as snapshot:
            snapshot.append([({'id': '1', 'title': 'A'}, '{"id":"1","title":"A"}')])
            snapshot.finish({'settings': {}})
        config_store.put('audio_scan_profiles', {pid: dict(id=pid, scope=scope, snapshot=snapshot.run)})
    else:
        config_store.put(key, dict(gaps=movie_store.Rows([1])))
        reader = config_store.get(key)['gaps']
        victim = reader.path
        config_store.put(key, dict(gaps=movie_store.Rows([2])))
        assert list(reader) == [1]

    unlink = Path.unlink

    def stop(path, *args, **kwargs):
        if path == victim and phase == 'before':
            os.kill(os.getpid(), signal.SIGKILL)
        unlink(path, *args, **kwargs)
        if path == victim and phase == 'after':
            os.kill(os.getpid(), signal.SIGKILL)

    with patch.object(Path, 'unlink', stop):
        if target == 'result':
            config_store.put(key, dict(gaps=movie_store.Rows([2])))
        elif target == 'reader':
            del reader
        else:
            config_store.recover_scans()


class ScanCleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config_store, _DATA_DIR=str(self.root), _cache={}))
        self.scope = 'a' * 64
        self.key = 'last_scan_' + self.scope

    @expected_logs(
        'app.services.config_store',
        'Legacy result cleanup deferred for last_scan_*',
        cause='DamagedCatalog: Conflicting copies of results',
    )
    @expected_logs(
        'app.services.config_store',
        'Legacy result cleanup deferred for last_scan_*',
        cause='OSError: unreadable',
    )
    def test_scoped_cleanup_requires_readable_rows_and_matching_mirror(self):
        old = self.root / (self.key + '.json')
        other = self.root / ('last_scan_' + 'b' * 64 + '.json')
        for path in (old, other):
            path.write_text('{"gaps":[]}')
        with patch.object(config_store, '_retire_result'):
            config_store.put(self.key, dict(gaps=movie_store.Rows([1])))
        catalog = config_store.Catalog(self.root, 'results')
        saved = catalog.mirror.read_bytes()
        (self.root / 'other').mkdir()
        other_catalog = config_store.Catalog(self.root / 'other', 'results')
        other_catalog.write({self.key: {}})
        catalog.mirror.write_bytes(other_catalog.primary.read_bytes())
        config_store._retire_result(self.key)
        self.assertTrue(old.exists())
        catalog.mirror.write_bytes(saved)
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

    @expected_logs(
        'app.services.config_store',
        'Legacy result cleanup deferred for tv_completeness_results',
        cause='InvalidHistory: Trailing episode data',
    )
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

    @unittest.skipUnless(hasattr(signal, 'SIGKILL'), 'Linux container interruption')
    def test_interrupted_cleanup_is_repeatable(self):
        for target in ('history', 'result', 'audio', 'reader'):
            for phase in ('before', 'after'):
                with self.subTest(target=target, phase=phase), tempfile.TemporaryDirectory() as folder, \
                        patch.object(config_store, '_DATA_DIR', folder):
                    result = subprocess.run([
                        sys.executable, '-c',
                        'import runpy,sys; runpy.run_path(sys.argv[1])["interrupt_cleanup"](*sys.argv[2:])',
                        os.path.abspath(__file__), folder, target, phase,
                    ], timeout=30, env={**os.environ, 'PYTHONPATH': os.pathsep.join(sys.path)})
                    self.assertEqual(result.returncode, -signal.SIGKILL)
                    config_store.recover_scans()
                    config_store.recover_scans()
                    root = Path(folder)
                    if target == 'history':
                        self.assertFalse((root / 'scan_history.json').exists())
                        self.assertEqual(list(config_store.get('scan_history')[0]['gaps']), [{'tmdbId': 1}])
                    elif target == 'audio':
                        pid = 'b' * 32
                        self.assertFalse((root / ('audio_scan_result_' + pid + '.json')).exists())
                        profile = config_store.get('audio_scan_profiles')[pid]
                        with audio_store.read(profile) as (_, rows):
                            self.assertEqual(list(rows), [{'id': '1', 'title': 'A'}])
                    else:
                        self.assertFalse((root / (self.key + '.json')).exists())
                        self.assertEqual(list(config_store.get(self.key)['gaps']), [2])
                        self.assertEqual(len(list(root.rglob('last_scan*.sqlite3'))), 1)
                    config_store.put(self.key, dict(gaps=movie_store.Rows([3])))
                    self.assertEqual(list(config_store.get(self.key)['gaps']), [3])

    @expected_logs(
        'app.services.config_store',
        'Legacy result cleanup deferred for last_scan_*',
        cause='PermissionError: busy',
    )
    def test_cleanup_io_error_is_retried_without_reverting_result(self):
        old = self.root / (self.key + '.json')
        old.write_text('{"gaps":[1]}')
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path == old:
                raise PermissionError('busy')
            unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail):
            config_store.put(self.key, dict(gaps=movie_store.Rows([2])))
        self.assertTrue(old.exists())
        self.assertEqual(list(config_store.get(self.key)['gaps']), [2])
        config_store.recover_scans()
        self.assertFalse(old.exists())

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
