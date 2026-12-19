import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from app.services import config_store
from app.services.schedule_service import ScheduleService
from app.services.tmdb_service import TmdbService


class TmdbCollectionFailureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache_path = Path(folder.name) / 'tmdb_cache.json'
        self.saved = {'tmdb_api_key': 'test-key'}
        for name, implementation in (
            ('get', self.saved.get), ('put', self.saved.__setitem__), ('data_dir', lambda: folder.name),
        ):
            patcher = patch.object(config_store, name, side_effect=implementation)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.movies = [{'tmdbId': 1, 'name': 'Owned movie'}]
        self.prior_gaps = [{'tmdbId': 2, 'name': 'Missing movie', 'year': '2020',
                            'collectionName': 'Collection', 'owned': False}]
        self.service = self.make_service()
        self.service.persist_last_scan(self.prior_gaps, [], set(), ['Movies'], '2026-01-01T00:00:00Z')
        self.prior = self.saved['last_scan']

    def make_service(self):
        service = TmdbService('https://tmdb.invalid', 'https://images.invalid')
        service._session.close()
        service._session = Mock()
        return service

    def run_manual_scan(self, incremental=False):
        with patch('app.services.tmdb_service.threading.Thread') as worker:
            used_incremental = self.service.start_scan(
                'test-key', self.movies, {1}, library_names=['Movies'], incremental=incremental,
            )
        job = worker.call_args.kwargs
        job['target'](*job['args'])
        return used_incremental

    def test_scheduled_rate_limit_preserves_results_and_does_not_notify(self):
        self.service._session.get.return_value = Mock(status_code=429)
        scheduler = ScheduleService()
        scheduler._app = SimpleNamespace(
            tmdb_service=self.service, plex_service=Mock(), notification_service=Mock(),
        )
        inventory = {'Movies': {'movies': self.movies, 'tmdbIds': [1]}}
        with patch('app.services.schedule_service.load_scan_library_cache', return_value=(inventory, None)):
            scheduler._run_movie_scan(['Movies'], 'plex')
        self.assertEqual(self.saved['last_scan'], self.prior)
        self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'error')
        self.assertIn('429', self.saved['scan_history'][0]['message'])
        scheduler._app.notification_service.notify_scan_results.assert_not_called()
        self.service._save_collection_cache()
        reloaded = self.make_service()
        self.assertEqual(reloaded._movie_collection_cache, {})
        reloaded._session.get.return_value = Mock(status_code=200, **{
            'json.return_value': {'belongs_to_collection': None},
        })
        scheduler._app.tmdb_service = reloaded
        with patch('app.services.schedule_service.load_scan_library_cache', return_value=(inventory, None)):
            scheduler._run_movie_scan(['Movies'], 'plex')
        self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'success')
        self.assertEqual(self.saved['last_scan']['gaps'], [])
        scheduler._app.notification_service.notify_scan_results.assert_called_once_with(
            0, 0, 'Movies', media_type='movie',
        )

    def test_manual_collection_details_failure_preserves_results(self):
        self.service._session.get.side_effect = [
            Mock(status_code=200, **{'json.return_value': {'belongs_to_collection': {'id': 10}}}),
            Mock(status_code=503),
        ]
        self.assertFalse(self.run_manual_scan())
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertIn('503', self.service.scan_progress['error'])
        self.assertEqual(self.service.last_completed_scan['gaps'], self.prior_gaps)
        self.assertEqual(self.saved['last_scan'], self.prior)
        self.assertEqual(self.saved['scan_history'][0]['status'], 'error')

    def test_incremental_timeout_can_recover_without_clearing_cache(self):
        self.service._session.get.side_effect = requests.Timeout('credential in exception')
        self.assertTrue(self.run_manual_scan(incremental=True))
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertIn('Could not reach TMDB', self.service.scan_progress['error'])
        self.assertNotIn('credential', self.service.scan_progress['error'])
        self.assertEqual(self.saved['last_scan'], self.prior)
        self.service._session.get.side_effect = [
            Mock(status_code=200, **{'json.return_value': {'belongs_to_collection': None}}),
        ]
        self.assertFalse(self.run_manual_scan())
        self.assertEqual(self.service.scan_progress['status'], 'done')
        self.assertEqual(self.saved['last_scan']['gaps'], [])
        reloaded = self.make_service()
        self.assertEqual(reloaded.find_gaps_for_movie('test-key', 1, {1}), ([], None))
        reloaded._session.get.assert_not_called()

    def test_failed_movie_id_resolution_can_be_retried(self):
        self.movies = [{'name': 'Owned movie'}]
        self.service._session.get.side_effect = [
            Mock(status_code=503),
            Mock(status_code=200, **{'json.return_value': {'results': []}}),
        ]
        self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertEqual(self.saved['last_scan'], self.prior)
        self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['status'], 'done')
        self.assertEqual(self.service._session.get.call_count, 2)

    def test_legacy_cache_rechecks_only_unverified_absences(self):
        self.cache_path.write_text(json.dumps({'version': 1, 'movie_collection': {
            '1': {'value': None, 'at': time.time()},
            '2': {'value': 10, 'at': time.time()},
        }}), encoding='utf-8')
        self.prior.pop('tmdb_lookup_complete', None)
        self.service = self.make_service()
        self.service._session.get.return_value = Mock(status_code=200, **{
            'json.return_value': {'belongs_to_collection': None},
        })
        self.assertFalse(self.run_manual_scan(incremental=True))
        self.assertEqual(self.service.scan_progress['status'], 'done')
        self.assertEqual(self.service._get_collection_id('test-key', 2), 10)
        self.service._session.get.assert_called_once()

    def test_malformed_movie_response_is_an_error_and_is_not_cached(self):
        self.service._session.get.return_value = Mock(status_code=200, **{'json.return_value': {}})
        gaps, error = self.service.find_gaps_for_movie('test-key', 1, {1})
        self.assertIsNone(gaps)
        self.assertIn('invalid', error)
        self.service._session.get.return_value.json.return_value = {'belongs_to_collection': None}
        self.assertEqual(self.service.find_gaps_for_movie('test-key', 1, {1}), ([], None))
        self.assertEqual(self.service._session.get.call_count, 2)
