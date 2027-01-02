import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from flask import Flask

from app.blueprints.recommendations import recommendations_bp
from app.blueprints.tvdb import tvdb_bp
from app.services import config_store
from app.services.schedule_service import ScheduleService
from app.services.tmdb_service import TmdbGapScanResult
from app.services.tvdb_service import TvdbFranchiseScanResult


class LibraryWorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder, _cache={}))
        self.app = Flask(__name__)
        self.app.register_blueprint(recommendations_bp, url_prefix='/api/recommendations')
        self.app.register_blueprint(tvdb_bp, url_prefix='/api/tvdb')
        self.app.tmdb_service = Mock(api_key='key', scan_progress={'status': 'idle'})
        self.app.tvdb_service = Mock(is_configured=True, scan_progress={'status': 'idle'})
        self.app.tmdb_service.find_gaps_for_movie.return_value = ([], None)
        self.app.tmdb_service.find_similar_movies.return_value = ([], None)
        self.app.tmdb_service.start_scan.return_value = False
        self.app.tvdb_service.find_gaps_for_show.return_value = ([], None)
        self.app.tvdb_service.get_lists_for_show.return_value = ({'hasOfficialList': True, 'customLists': []}, None)
        self.media = Mock(movies_cache={}, shows_cache={})
        self.app.plex_service = self.media
        self.app.notification_service = Mock()
        self.media.get_movies.side_effect = lambda name: self.load_library(name, 'movie')
        self.media.get_shows.side_effect = lambda name: self.load_library(name, 'tv')
        self.media.get_movie_inventory.side_effect = lambda name, *, refresh: self.get_inventory(name, 'movie')
        self.media.get_show_inventory.side_effect = lambda name, *, refresh: self.get_inventory(name, 'tv')
        self.client = self.app.test_client()

    def get_inventory(self, name, media_type):
        _, error = self.load_library(name, media_type)
        cache = self.media.shows_cache if media_type == 'tv' else self.media.movies_cache
        return (cache[name] if not error else None), error

    def load_library(self, name, media_type):
        if name == 'Broken':
            return None, 'HTTP 503'
        if name == 'Empty':
            if media_type == 'tv':
                self.media.shows_cache[name] = {'shows': [], 'tvdbIds': []}
            else:
                self.media.movies_cache[name] = {'movies': [], 'tmdbIds': []}
            return [], None
        item = {'name': name, 'year': 2020, 'tmdbId': 10, 'tvdbId': 20}
        if media_type == 'tv':
            self.media.shows_cache[name] = {'shows': [item], 'tvdbIds': [20]}
        else:
            self.media.movies_cache[name] = {'movies': [item], 'tmdbIds': [10]}
        return [item], None

    def request_workflow(self, path, names):
        if path.endswith('/scan'):
            return self.client.post(path, json={'libraryNames': names})
        return self.client.get(path, query_string={'movieId': 10, 'tvdbId': 20, 'libraryNames': names})

    def test_all_ownership_workflows_load_cold_libraries(self):
        for path in ['/api/recommendations/movie', '/api/recommendations/similar',
                     '/api/recommendations/scan', '/api/tvdb/show', '/api/tvdb/scan']:
            with self.subTest(path=path):
                self.media.movies_cache.clear()
                self.media.shows_cache.clear()
                self.assertEqual(self.request_workflow(path, ['Library']).status_code, 200)
                cache = self.media.shows_cache if '/tvdb/' in path else self.media.movies_cache
                self.assertIn('Library', cache)
        self.assertEqual(self.app.tmdb_service.find_gaps_for_movie.call_args.kwargs['owned_tmdb_ids'], {10})
        self.assertEqual(self.app.tvdb_service.find_gaps_for_show.call_args.args[1], {20})
        self.assertEqual(self.app.tmdb_service.start_scan.call_args.kwargs['owned_movies'][0]['libraries'], ['Library'])

    def test_movie_scan_preserves_all_libraries_for_duplicate_owned_movies(self):
        response = self.client.post('/api/recommendations/scan', json={
            'libraryNames': ['Movies', 'Archive'],
        })
        self.assertEqual(response.status_code, 200)
        owned = self.app.tmdb_service.start_scan.call_args.kwargs['owned_movies']
        self.assertEqual(len(owned), 1)
        self.assertEqual(owned[0]['libraries'], ['Movies', 'Archive'])

    def test_partial_library_failures_abort_all_ownership_workflows(self):
        for path in ['/api/recommendations/movie', '/api/recommendations/similar',
                     '/api/recommendations/scan', '/api/tvdb/show', '/api/tvdb/scan']:
            with self.subTest(path=path):
                response = self.request_workflow(path, ['Library', 'Broken'])
                self.assertEqual(response.status_code, 502)
                self.assertIn('Broken', response.json['error'])
        self.app.tmdb_service.find_gaps_for_movie.assert_not_called()
        self.app.tmdb_service.find_similar_movies.assert_not_called()
        self.app.tmdb_service.start_scan.assert_not_called()
        self.app.tvdb_service.find_gaps_for_show.assert_not_called()
        self.app.tvdb_service.start_scan.assert_not_called()

    def test_refresh_scan_does_not_reuse_stale_ownership_after_a_failure(self):
        for flag in ('freshScan', 'incremental'):
            with self.subTest(flag=flag):
                self.load_library('Broken', 'movie')
                self.media.movies_cache['Broken'] = {'movies': [{'tmdbId': 10}], 'tmdbIds': [10]}
                response = self.client.post('/api/recommendations/scan', json={
                    'libraryNames': ['Library', 'Broken'], flag: True,
                })
                self.assertEqual(response.status_code, 502)
        self.app.tmdb_service.start_scan.assert_not_called()

    def test_missing_inventory_is_an_error_for_manual_and_scheduled_scans(self):
        self.media.get_movie_inventory.side_effect = lambda name, *, refresh: (
            (None, None) if name == 'Missing' else self.get_inventory(name, 'movie')
        )
        response = self.request_workflow('/api/recommendations/scan', ['Empty', 'Missing'])
        self.assertEqual(response.status_code, 502)
        self.assertIn('Could not load library "Missing": No inventory returned', response.json['error'])
        self.app.tmdb_service.start_scan.assert_not_called()

        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = self.app
        scheduler._record_last_run = Mock()
        scheduler._run_movie_scan(['Empty', 'Missing'], 'plex')
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['status'], 'error')
        self.app.tmdb_service.persist_last_scan.assert_not_called()
        self.app.notification_service.notify_scan_results.assert_not_called()

    def test_manual_movie_scan_can_load_while_a_scheduled_scan_loads_other_libraries(self):
        self.enterContext(patch("app.services.scan_history.record"))
        self.media.get_active_server.return_value = {'server': 'Test server', 'token': 'test-token'}
        loading_b, resume_b = threading.Event(), threading.Event()
        ids = {'A': 1, 'B': 2, 'C': 3}

        def fetch(name, *, refresh):
            self.assertTrue(refresh)
            if name == 'B':
                loading_b.set()
                self.assertTrue(resume_b.wait(5))
            return {'movies': [{'name': name, 'tmdbId': ids[name]}], 'tmdbIds': [ids[name]]}, None

        self.media.get_movie_inventory.side_effect = fetch
        self.app.tmdb_service.find_collection_gaps.return_value = TmdbGapScanResult()
        self.app.tmdb_service.notification_gaps.return_value = []
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = self.app
        scheduler._record_last_run = Mock()
        with ThreadPoolExecutor(2) as pool:
            scheduled = pool.submit(scheduler._run_for_connection, scheduler._run_movie_scan, ['A', 'B'], 'plex')
            try:
                self.assertTrue(loading_b.wait(5))
                manual = pool.submit(self.app.test_client().post, '/api/recommendations/scan',
                                     json={'libraryNames': ['C']})
                self.assertEqual(manual.result(timeout=5).status_code, 200)
            finally:
                resume_b.set()
            scheduled.result(timeout=5)

        manual_args = self.app.tmdb_service.start_scan.call_args.kwargs
        scheduled_args = self.app.tmdb_service.find_collection_gaps.call_args.kwargs
        self.assertEqual(manual_args['owned_tmdb_ids'], {3})
        self.assertEqual(scheduled_args['owned_tmdb_ids'], {1, 2})
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['status'], 'success')

    def test_manual_scans_refresh_warm_inventory_and_accept_an_emptied_library(self):
        self.media.movies_cache['Empty'] = {'movies': [{'tmdbId': 10}], 'tmdbIds': [10]}
        self.media.shows_cache['Empty'] = {'shows': [{'tvdbId': 20}], 'tvdbIds': [20]}
        self.assertEqual(self.request_workflow('/api/recommendations/scan', ['Empty']).status_code, 200)
        self.assertEqual(self.request_workflow('/api/tvdb/scan', ['Empty']).status_code, 200)
        movie_args = self.app.tmdb_service.start_scan.call_args.kwargs
        tv_args = self.app.tvdb_service.start_scan.call_args.kwargs
        self.assertEqual(movie_args['owned_movies'], [])
        self.assertEqual(movie_args['owned_tmdb_ids'], set())
        self.assertEqual(tv_args['owned_shows'], [])
        self.assertEqual(tv_args['owned_series_ids'], set())

    def test_scheduled_scans_store_empty_results_when_the_library_is_emptied(self):
        self.enterContext(patch("app.services.scan_history.record"))
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = self.app
        scheduler._record_last_run = Mock()
        self.app.tmdb_service.find_collection_gaps.return_value = TmdbGapScanResult()
        self.app.tvdb_service.find_franchise_gaps.return_value = TvdbFranchiseScanResult()
        scheduler._run_movie_scan(['Empty'], 'plex')
        self.assertEqual(self.app.tmdb_service.persist_last_scan.call_args.args[0], [])
        scheduler._run_tv_scan(['Empty'], 'plex')
        self.assertEqual(self.app.tvdb_service.persist_last_scan.call_args.args[0].gaps, [])
        self.assertEqual([call.kwargs['status'] for call in scheduler._record_last_run.call_args_list],
                         ['success', 'success'])
        self.app.notification_service.notify_scan_results.assert_not_called()

    @patch('app.services.schedule_service.config_store.put')
    def test_scheduled_partial_failures_do_not_persist_results_or_notify(self, put):
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = self.app
        scheduler._record_last_run = Mock()
        scheduler._run_movie_scan(['Library', 'Broken'], 'plex')
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['status'], 'error')
        scheduler._run_tv_scan(['Library', 'Broken'], 'plex')
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['status'], 'error')
        self.app.tmdb_service.find_collection_gaps.assert_not_called()
        self.app.tmdb_service.persist_last_scan.assert_not_called()
        self.app.tvdb_service.find_franchise_gaps.assert_not_called()
        self.app.notification_service.notify_scan_results.assert_not_called()
        put.assert_not_called()


if __name__ == '__main__':
    unittest.main()
