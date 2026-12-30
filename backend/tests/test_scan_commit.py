"""Interrupt real manual workers at the two manifest boundaries."""
import gc
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import config_store, movie_store, scan_history
from app.services.scan_progress import ScanProgressTracker
from app.services.tmdb_service import TmdbGapScanResult, TmdbService
from app.services.tvdb_service import TvdbFranchiseScanResult, TvdbService


def run_worker(kind, tracker, mid=2):
    token = tracker.begin(total=1, total_owned=1, libraries=['Lab'])
    rows = movie_store.Rows([dict(tmdbId=mid, tvdbId=mid, name='Test', year='2001')])
    if kind == 'tvdb':
        service = TvdbService.__new__(TvdbService)
        service._scan = tracker
        service.find_franchise_gaps = lambda *a: TvdbFranchiseScanResult(gaps=rows)
        service._run_scan([], {1}, False, ['Lab'], token)
    else:
        service = TmdbService.__new__(TmdbService)
        if kind == 'movie':
            service._scan = tracker
            service.find_collection_gaps = lambda *a, **kw: TmdbGapScanResult(gaps=rows)
            service._run_scan('fixture', [], {1}, False, ['Lab'], token)
        else:
            service._tv_scan = tracker
            service.find_tv_recommendation_gaps = lambda *a: TmdbGapScanResult(gaps=rows)
            service._run_tv_scan([], {1}, False, ['Lab'], token)


def interrupt(folder, key, kind, point):
    config_store._DATA_DIR = folder
    config_store._cache = {}  # Match the parent's fresh directory in this subprocess.
    tracker = ScanProgressTracker(extra_fields={}, seed_key=key)
    write = config_store._publish_manifest

    def stop():
        assert tracker.snapshot['status'] == 'scanning'
        os.kill(os.getpid(), signal.SIGKILL)

    def cut(name, data):
        if point == 'before-history' and name == 'scan_history.v1':
            stop()
        if point == 'before-result' and name == key + '.v1':
            stop()
        write(name, data)
        if point == 'after-result' and name == key + '.v1':
            stop()

    with patch.object(config_store, '_publish_manifest', cut):
        run_worker(kind, tracker)


class ScanCommitTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(config_store, '_cache', {}))

    kinds = [('movie', 'last_scan'), ('tmdb', 'last_tv_scan_tmdb'), ('tvdb', 'last_tv_scan_tvdb')]

    @unittest.skipUnless(hasattr(signal, 'SIGKILL'), 'Linux container interruption')
    def test_interrupted_publication_never_exposes_unarchived_result(self):
        for kind, key in self.kinds:
            for point in ('before-history', 'before-result', 'after-result'):
                with self.subTest(kind=kind, point=point), tempfile.TemporaryDirectory() as folder, \
                        patch.object(config_store, '_DATA_DIR', folder):
                    run_worker(kind, ScanProgressTracker(extra_fields={}, seed_key=key), 1)
                    child = subprocess.run([
                        sys.executable, '-c',
                        'import runpy,sys; runpy.run_path(sys.argv[1])["interrupt"](*sys.argv[2:])',
                        os.path.abspath(__file__), folder, key, kind, point,
                    ], timeout=30, env={**os.environ, 'PYTHONPATH': os.pathsep.join(sys.path)})
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    config_store.recover_scans()
                    config_store.recover_scans()
                    history = scan_history.load(include_gaps=True)
                    ids = [next(iter(row['gaps']))['tmdbId'] for row in history]
                    self.assertEqual(ids, [1] if point == 'before-history' else [2, 1])
                    restored = ScanProgressTracker(extra_fields={}, seed_key=key)
                    latest = next(iter(restored.snapshot['gaps']))['tmdbId']
                    self.assertEqual(latest, 2 if point == 'after-result' else 1)
                    run_worker(kind, restored, 3)
                    self.assertEqual(restored.snapshot['status'], 'done')
                    self.assertEqual(len(scan_history.load()), len(ids) + 1)

    def test_repeated_publication_releases_old_workspaces_and_caps_history(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(config_store, '_DATA_DIR', folder):
            tracker = ScanProgressTracker(extra_fields={}, seed_key='last_scan')
            references = []
            for mid in range(1, 53):
                run_worker('movie', tracker, mid)
                rows = tracker.snapshot['gaps']
                self.assertIsNotNone(rows.path)
                self.assertEqual(next(iter(rows))['tmdbId'], mid)
                references.append(weakref.ref(rows))
                # Only the current result and its incremental ownership keys.
                self.assertEqual(len(list((Path(folder) / 'results').glob('last_scan.*.sqlite3'))), 2)
                self.assertEqual(len(list((Path(folder) / 'history').glob('scan_history.*.sqlite3'))), min(mid, 50))
            gc.collect()
            self.assertTrue(all(ref() is None for ref in references[:-1]))
            history = scan_history.load(include_gaps=True)
            self.assertEqual([next(iter(item['gaps']))['tmdbId'] for item in history],
                             list(range(52, 2, -1)))

    def test_history_workspace_preserves_boundaries_and_posters(self):
        for size in (0, 1, 128, 129):
            with self.subTest(size=size):
                items = [dict(name='Épisode\\n' + str(i), posterUrl=None) for i in range(size)]
                if size == 129:
                    items.append(dict(name='x' * 300000))
                rows = movie_store.HistoryRows(iter(items))
                self.assertEqual(list(rows), items)
                self.assertEqual(rows.db.execute('SELECT total, posters FROM summary').fetchone(),
                                 (len(items), size != 129))
                if items:
                    self.assertEqual(rows.page_by_position([len(items)])[len(items)], items[-1])

    def test_slow_tv_history_does_not_expose_done_or_block_movies(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(config_store, '_DATA_DIR', folder):
            tv = ScanProgressTracker(extra_fields={}, seed_key='last_tv_scan_tmdb')
            movie = ScanProgressTracker(extra_fields={}, seed_key='last_scan')
            entered, release = Event(), Event()
            record = scan_history.record

            def pause(**entry):
                if entry['media_type'] == 'tv':
                    entered.set()
                    if not release.wait(10):
                        raise TimeoutError('History was not released')
                record(**entry)

            with patch.object(scan_history, 'record', pause), ThreadPoolExecutor(2) as pool:
                worker = pool.submit(run_worker, 'tmdb', tv)
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(tv.snapshot['status'], 'scanning')
                    self.assertEqual(tv.completed_snapshot['status'], 'idle')
                    pool.submit(run_worker, 'movie', movie).result(timeout=5)
                    self.assertEqual(movie.snapshot['status'], 'done')
                    self.assertEqual([e['mediaType'] for e in scan_history.load()], ['movie'])
                finally:
                    release.set()
                worker.result(timeout=5)
            self.assertEqual(tv.snapshot['status'], 'done')
            self.assertEqual([e['mediaType'] for e in scan_history.load()], ['tv', 'movie'])
            self.assertEqual(config_store.get('last_tv_scan_tmdb')['completed_at'],
                             tv.snapshot['completed_at'])

    @expected_logs(
        'app.services.scan_progress',
        'Failed to persist last_scan: disk full',
        'Failed to persist last_tv_scan_tmdb: disk full',
        'Failed to persist last_tv_scan_tvdb: disk full',
    )
    @expected_logs('app.services.tmdb_service', 'TMDB TV scan failed', level='ERROR', cause='OSError: disk full')
    @expected_logs('app.services.tvdb_service', 'TVDB scan failed', level='ERROR', cause='OSError: disk full')
    def test_write_failures_do_not_report_success(self):
        for kind, key in self.kinds:
            for broken in ('scan_history', key):
                with self.subTest(kind=kind, broken=broken), tempfile.TemporaryDirectory() as folder, \
                        patch.object(config_store, '_DATA_DIR', folder):
                    tracker = ScanProgressTracker(extra_fields={}, seed_key=key)
                    write = config_store._publish_manifest

                    def fail(name, data):
                        if name == broken + '.v1':
                            raise OSError('disk full')
                        write(name, data)

                    with patch.object(config_store, '_publish_manifest', fail):
                        run_worker(kind, tracker)
                    self.assertEqual(tracker.snapshot['status'], 'error')
                    self.assertIsNone(config_store.get(key))

    def test_commit_point_preserves_cancel_and_newer_generation(self):
        tracker = ScanProgressTracker(extra_fields={}, seed_key='last_scan')
        first = tracker.begin(total=1, total_owned=1, libraries=['A'])
        self.assertTrue(tracker.cancel())
        self.assertFalse(tracker.accept_result(first))
        second = tracker.begin(total=1, total_owned=1, libraries=['B'])
        self.assertTrue(tracker.accept_result(second))
        self.assertFalse(tracker.cancel())
        third = tracker.begin(total=1, total_owned=1, libraries=['C'])
        self.assertFalse(tracker.finish(second, gaps=[], total_owned=1, completed_at='old'))
        self.assertTrue(tracker.is_current(third))
        self.assertEqual(tracker.snapshot['status'], 'scanning')
