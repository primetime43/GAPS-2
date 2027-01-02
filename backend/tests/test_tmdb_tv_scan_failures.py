import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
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


class TmdbTvScanFailureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.libraries = ['TV', 'Anime']
        self.shows = [
            {'tmdbId': 1, 'name': 'First source', 'libraries': ['TV']},
            {'tmdbId': 2, 'name': 'Second source', 'year': 2020, 'libraries': ['TV', 'Anime']},
            {'tmdbId': 3, 'name': 'Third source', 'libraries': ['Anime']},
        ]
        self.prior = {
            'provider': 'tmdb', 'gaps': [{'tmdbId': 99, 'name': 'Previously missing'}],
            'libraries': self.libraries, 'completed_at': '2026-01-01T00:00:00Z',
        }
        self.saved = {
            'tmdb_api_key': 'test-key', 'preferences': {'tvMetadataProvider': 'tmdb'},
            'last_tv_scan_tmdb': self.prior,
        }
        for method, implementation in (
            ('get', self.saved.get), ('put', self.saved.__setitem__), ('data_dir', lambda: folder.name),
        ):
            patcher = patch.object(config_store, method, side_effect=implementation)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = self.make_service()
        self.service._session.get.side_effect = self.get_recommendations
        self.responses = {
            1: self.response(2, 10),
            2: self.response(status=404),
            3: self.response(10, 30),
        }

    def make_service(self):
        service = TmdbService('https://tmdb.invalid', 'https://images.invalid')
        self.addCleanup(service._movie_db.db.close)
        service._session.close()
        service._session = Mock()
        return service

    @staticmethod
    def response(*ids, status=200, headers=None):
        return Mock(status_code=status, headers=headers or {}, **{'json.return_value': {
            'results': [{'id': series_id, 'name': f'Show {series_id}', 'first_air_date': '2020-01-01'} for series_id in ids],
        }})

    def get_recommendations(self, url, **_kwargs):
        source_id = int(url.removeprefix('https://tmdb.invalid/tv/').split('/')[0])
        response = self.responses[source_id]
        if isinstance(response, list):
            response = response.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def run_manual_scan(self, show_existing=False):
        with patch('app.services.tmdb_service.threading.Thread') as worker:
            self.service.start_tv_scan(self.shows, {1, 2, 3}, show_existing, self.libraries)
        job = worker.call_args.kwargs
        job['target'](*job['args'])
        return self.service.tv_scan_progress

    def test_manual_scan_keeps_recommendations_from_sources_checked_after_a_404(self):
        with patch('app.services.tmdb_service.ThreadPoolExecutor',
                   side_effect=lambda **_: ThreadPoolExecutor(max_workers=1)):
            progress = self.run_manual_scan()

        self.assertEqual(progress['status'], 'done')
        self.assertEqual(progress['processed'], 3)
        self.assertEqual(progress['franchises_found'], 2)
        self.assertIn('"Second source" (2020), TMDB 2 in TV, Anime: HTTP 404', progress['scan_warning'])
        self.assertEqual(
            [(gap['tmdbId'], gap['recommendationSource'], gap['libraries']) for gap in progress['gaps']],
            [(10, 'First source', ['TV']), (10, 'Third source', ['Anime']), (30, 'Third source', ['Anime'])],
        )
        self.assertEqual(self.saved['last_tv_scan_tmdb']['last_verified'], self.prior)
        self.assertEqual(self.saved['scan_history'][0]['status'], 'partial')
        self.assertEqual(self.saved['scan_history'][0]['provider'], 'tmdb')
        self.assertEqual(self.make_service().last_completed_tv_scan['scan_warning'], progress['scan_warning'])

        # A valid empty recommendations page verifies the recovered source.
        self.responses[2] = self.response()
        progress = self.run_manual_scan()
        self.assertEqual(progress['scan_warning'], '')
        self.assertEqual(progress['franchises_found'], 3)
        self.assertEqual(self.saved['scan_history'][0]['status'], 'success')
        self.assertNotIn('last_verified', self.saved['last_tv_scan_tmdb'])

    def test_scheduled_partial_scan_checks_ownership_and_warns_even_when_no_gaps_remain(self):
        inventory = {
            library: {
                'shows': [show for show in self.shows if library in show['libraries']],
                'tmdbIds': [show['tmdbId'] for show in self.shows if library in show['libraries']],
            }
            for library in self.libraries
        }
        notifications = NotificationService()
        notifications.get_config = Mock(return_value={'email': {'enabled': True}, 'discord': {}, 'telegram': {}})
        notifications.notify = Mock(return_value=(True, ''))
        scheduler = ScheduleService()
        scheduler._app = SimpleNamespace(
            tmdb_service=self.service, tvdb_service=Mock(), plex_service=Mock(), notification_service=notifications,
        )
        with patch('app.services.schedule_service.load_scan_library_cache', return_value=(inventory, None)):
            for ignored in ([], [10, 30]):
                self.saved['ignored_tmdb_shows'] = ignored
                scheduler._run_tv_scan(self.libraries, 'plex')
                self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'partial')
                saved = self.saved['last_tv_scan_tmdb']
                self.assertEqual(saved['last_verified'], self.prior)
                self.assertEqual([gap['tmdbId'] for gap in saved['gaps'] if gap['owned']], [2])
        self.assertEqual(self.saved['schedule_run_history'][0]['missing'], 0)
        self.assertEqual(notifications.notify.call_count, 2)
        self.assertIn('Shows that could not be checked: 1', notifications.notify.call_args.args[2])
        self.assertIn('Verified missing shows matching notification filters: 0', notifications.notify.call_args.args[2])
        self.assertNotIn('library is complete', notifications.notify.call_args.args[2])
        self.assertEqual(sum('/tv/2/' in call.args[0] for call in self.service._session.get.call_args_list), 2)

    def test_invalid_payload_and_timeout_are_isolated_and_rate_limits_are_retried(self):
        self.responses[1] = [self.response(status=429, headers={'Retry-After': '0'}), self.response(10)]
        self.responses[2] = requests.Timeout('token=private')
        self.responses[3].json.return_value = {'results': None}
        with patch('app.services.tmdb_service.time.sleep'):
            progress = self.run_manual_scan()

        self.assertEqual(progress['status'], 'done')
        self.assertEqual([gap['tmdbId'] for gap in progress['gaps']], [10])
        self.assertIn('1 of 3 shows checked, 2 unchecked', progress['scan_warning'])
        self.assertIn('TMDB request timed out', progress['scan_warning'])
        self.assertIn('invalid recommendations', progress['scan_warning'])
        self.assertNotIn('private', progress['scan_warning'])
        self.assertEqual(self.service._session.get.call_count, 5)

    @expected_logs(
        'app.services.tmdb_service',
        'TMDB TV scan failed: TMDB denied the TV recommendation scan. *HTTP 401',
        'TMDB TV scan failed: TMDB could not verify recommendations for any shows. *HTTP 503*',
    )
    def test_auth_and_outage_failures_preserve_previous_results(self):
        with patch('app.services.tmdb_service.time.sleep'):
            for status, diagnostic in ((401, 'Check the TMDB API key'), (503, 'could not verify recommendations')):
                with self.subTest(status=status):
                    self.responses = {item: self.response(status=status) for item in (1, 2, 3)}
                    progress = self.run_manual_scan()
                    self.assertEqual(progress['status'], 'error')
                    self.assertIn(diagnostic, progress['error'])
                    self.assertIn(f'HTTP {status}', progress['error'])
                    self.assertEqual(self.saved['last_tv_scan_tmdb'], self.prior)
                    self.assertEqual(self.saved['scan_history'][0]['status'], 'error')

    def test_cancelled_scan_does_not_publish_warnings_or_replace_previous_results(self):
        def cancel(*_args, **_kwargs):
            self.service.cancel_tv_scan()
            return self.response(status=404)

        self.service._session.get.side_effect = cancel
        self.assertEqual(self.run_manual_scan()['status'], 'cancelled')
        self.assertEqual(self.saved['last_tv_scan_tmdb'], self.prior)
        self.assertNotIn('scan_history', self.saved)
