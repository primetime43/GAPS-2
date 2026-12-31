import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import config_store
from app.services.notification_service import NotificationService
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
        self.addCleanup(service._movie_db.db.close)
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

    @staticmethod
    def response(status=200, data=None, headers=None):
        return Mock(status_code=status, headers=headers or {}, **{'json.return_value': data})

    def use_responses(self, responses):
        self.service._session.get.side_effect = lambda url, **_: responses[url.removeprefix('https://tmdb.invalid')]

    @classmethod
    def collection(cls, name, *ids):
        return cls.response(data={
            'name': name,
            'parts': [{'id': movie_id, 'title': f'Movie {movie_id}', 'release_date': '2020-01-01'} for movie_id in ids],
        })

    @expected_logs(
        'app.services.schedule_service',
        'Scheduled movie scan failed for *: TMDB could not verify any movies. *: HTTP 429',
        level='ERROR',
    )
    def test_scheduled_rate_limit_preserves_results_and_does_not_notify(self):
        self.service._session.get.return_value = self.response(429, headers={'Retry-After': '120'})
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
            Mock(status_code=503),
        ]
        with patch('app.services.tmdb_service.time.sleep'):
            self.assertFalse(self.run_manual_scan())
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertIn('503', self.service.scan_progress['error'])
        self.assertEqual(self.service.last_completed_scan['gaps'], self.prior_gaps)
        self.assertEqual(self.saved['last_scan'], self.prior)
        self.assertEqual(self.saved['scan_history'][0]['status'], 'error')

    def test_incremental_timeout_can_recover_without_clearing_cache(self):
        self.service._session.get.side_effect = requests.Timeout('credential in exception')
        with patch('app.services.tmdb_service.time.sleep'):
            self.assertTrue(self.run_manual_scan(incremental=True))
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertIn('TMDB request timed out', self.service.scan_progress['error'])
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
            Mock(status_code=503),
            Mock(status_code=200, **{'json.return_value': {'results': []}}),
        ]
        with patch('app.services.tmdb_service.time.sleep'):
            self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertEqual(self.saved['last_scan'], self.prior)
        self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['status'], 'done')
        self.assertEqual(self.service._session.get.call_count, 3)

    def test_scheduled_runs_keep_checking_other_movies_after_a_persistent_404(self):
        inventory = {
            'Movies': {'movies': [{'tmdbId': 1, 'name': 'First'}, {'tmdbId': 3, 'name': 'Third'}], 'tmdbIds': [1, 3]},
            'Anime': {'movies': [{'tmdbId': 2, 'name': 'Broken', 'year': 2020}], 'tmdbIds': []},
        }
        self.use_responses({
            '/movie/1': self.response(data={'belongs_to_collection': {'id': 10}}),
            '/movie/2': self.response(404),
            '/movie/3': self.response(data={'belongs_to_collection': {'id': 30}}),
            '/collection/10': self.collection('First collection', 1, 2),
            '/collection/30': self.collection('Third collection', 3, 4),
        })
        notifications = NotificationService()
        notifications.get_config = Mock(return_value={'email': {'enabled': True}, 'discord': {}, 'telegram': {}})
        notifications.notify = Mock(return_value=(True, ''))
        scheduler = ScheduleService()
        scheduler._app = SimpleNamespace(
            tmdb_service=self.service, plex_service=Mock(), notification_service=notifications,
        )
        with patch('app.services.schedule_service.load_scan_library_cache', return_value=(inventory, None)):
            for ignored_movies in ([], [4]):
                self.saved['ignored_movies'] = ignored_movies
                scheduler._run_movie_scan(['Movies', 'Anime'], 'plex')
                saved = self.saved['last_scan']
                self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'partial')
                self.assertEqual(self.saved['scan_history'][0]['status'], 'partial')
                self.assertFalse(saved['tmdb_lookup_complete'])
                self.assertEqual(saved['last_verified'], self.prior)
                self.assertEqual([gap['tmdbId'] for gap in saved['gaps'] if not gap['owned']], [4])
                self.assertEqual(saved['gaps'][1]['libraries'], ['Anime', 'Movies'])
                self.assertIn('"Broken" (2020), TMDB 2 in Anime: HTTP 404', saved['scan_warning'])
        calls = self.service._session.get.call_args_list
        self.assertEqual(sum(call.args[0].endswith('/movie/2') for call in calls), 2)
        self.assertEqual(sum(call.args[0].endswith('/collection/30') for call in calls), 1)
        self.assertEqual(notifications.notify.call_count, 2)
        self.assertIn('Movies that could not be checked: 1', notifications.notify.call_args.args[2])
        self.assertIn('Verified missing movies matching notification filters: 0', notifications.notify.call_args.args[2])
        self.assertNotIn('library is complete', notifications.notify.call_args.args[2])
        self.assertEqual(self.make_service().last_completed_scan['scan_warning'], saved['scan_warning'])

    def test_incremental_collection_failure_rebuilds_current_results_and_retries_next_scan(self):
        self.movies = [{'tmdbId': i, 'name': f'Movie {i}'} for i in (1, 2, 3)]
        self.service.persist_last_scan(self.prior_gaps, self.movies[:1], {1}, ['Movies'], '2026-01-02T00:00:00Z')
        prior = self.saved['last_scan']
        responses = {
            '/movie/1': self.response(data={'belongs_to_collection': {'id': 10}}),
            '/movie/2': self.response(data={'belongs_to_collection': {'id': 20}}),
            '/movie/3': self.response(data={'belongs_to_collection': {'id': 30}}),
            '/collection/10': self.collection('Old collection', 1, 11),
            '/collection/20': self.response(404),
            '/collection/30': self.collection('New collection', 3, 33),
        }
        self.use_responses(responses)
        self.assertTrue(self.run_manual_scan(incremental=True))
        progress = self.service.scan_progress
        self.assertEqual(progress['status'], 'done')
        self.assertIn('Collection 20', progress['scan_warning'])
        self.assertEqual({gap['tmdbId'] for gap in progress['gaps']}, {11, 33})
        self.assertEqual(self.saved['last_scan']['last_verified'], prior)
        self.assertNotIn(20, self.service._collection_cache)

        responses['/collection/20'] = self.collection('Recovered collection', 2, 22)
        self.service._session.get.reset_mock()
        self.assertFalse(self.run_manual_scan(incremental=True))
        self.assertEqual(self.service.scan_progress['scan_warning'], '')
        self.assertEqual({gap['tmdbId'] for gap in self.service.scan_progress['gaps']}, {11, 22, 33})
        self.assertTrue(self.saved['last_scan']['tmdb_lookup_complete'])
        self.assertNotIn('last_verified', self.saved['last_scan'])
        self.service._session.get.assert_called_once()

    def test_unknown_ownership_does_not_publish_unverified_missing_movies(self):
        self.movies.append({'name': 'Localized title', 'year': 2020, 'imdbId': 'tt123'})
        self.use_responses({
            '/movie/1': self.response(data={'belongs_to_collection': {'id': 10}}),
            '/find/tt123': self.response(404),
            '/collection/10': self.collection('Franchise', 1, 2),
        })
        self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['gaps'], [])
        self.assertIn('TMDB can identify', self.service.scan_progress['scan_warning'])
        self.assertEqual(self.saved['last_scan']['last_verified'], self.prior)

    def test_authentication_error_preserves_the_previous_scan(self):
        self.movies.append({'name': 'Forbidden movie', 'tmdbId': 3})
        self.use_responses({
            '/movie/1': self.response(data={'belongs_to_collection': None}),
            '/movie/3': self.response(401),
        })
        self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertIn('Check the TMDB API key', self.service.scan_progress['error'])
        self.assertEqual(self.saved['last_scan'], self.prior)

    def test_quick_update_retries_an_unchanged_movie_after_a_failed_full_scan(self):
        self.service.persist_last_scan(self.prior_gaps, self.movies, {1}, ['Movies'], '2026-01-02T00:00:00Z')
        before = self.saved['last_scan']
        self.service._session.get.return_value = self.response(404)
        self.run_manual_scan()
        self.assertEqual(self.service.scan_progress['status'], 'error')
        self.assertEqual(self.saved['last_scan'], before)

        self.service._session.get.return_value = self.response(data={'belongs_to_collection': None})
        self.service._session.get.reset_mock()
        self.assertFalse(self.run_manual_scan(incremental=True))
        self.assertEqual(self.service.scan_progress['status'], 'done')
        self.service._session.get.assert_called_once()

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
