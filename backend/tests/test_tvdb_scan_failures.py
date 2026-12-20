import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from app.services import config_store
from app.services.schedule_service import ScheduleService
from app.services.tvdb_service import CONFIG_KEY, TvdbService


def response(status, data=None):
    result = Mock(status_code=status)
    result.json.return_value = {'data': data}
    return result


class TvdbScanFailureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.prior = {
            'provider': 'tvdb', 'gaps': [{'tvdbId': 99, 'name': 'Previously missing'}],
            'libraries': ['TV', 'Anime'], 'completed_at': '2026-01-01T00:00:00Z',
        }
        self.saved = {'last_tv_scan_tvdb': self.prior, CONFIG_KEY: {'api_key': 'test-key'}}
        for name, implementation in (
            ('get', self.saved.get), ('put', self.saved.__setitem__), ('data_dir', lambda: folder.name),
        ):
            patcher = patch.object(config_store, name, side_effect=implementation)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = TvdbService('https://tvdb.invalid')
        self.service._session.close()
        self.service._session = Mock()
        self.service._get_token = Mock(return_value='test-token')
        self.service._session.get.side_effect = self.get
        self.shows = [
            {'tvdbId': 1, 'name': 'First show', 'libraries': ['TV']},
            {'tvdbId': 2, 'name': 'Second show', 'libraries': ['Anime']},
        ]
        self.libraries = ['TV', 'Anime']
        self.responses = {
            '/series/1/extended': response(200, {
                'name': 'First show', 'lists': [{'id': 10, 'isOfficial': True}],
            }),
            '/series/2/extended': response(200, {'name': 'Second show', 'lists': []}),
            '/lists/10/extended': response(200, {
                'name': 'Franchise', 'entities': [{'seriesId': 1}, {'seriesId': 3}, {'seriesId': 4}],
            }),
            '/series/3/extended': response(200, {'name': 'First missing show'}),
            '/series/4/extended': response(200, {'name': 'Second missing show'}),
        }

    def get(self, url, **_kwargs):
        result = self.responses[url.removeprefix('https://tvdb.invalid')]
        if isinstance(result, Exception):
            raise result
        return result

    def run_manual(self):
        with patch('app.services.tvdb_service.threading.Thread') as worker:
            self.service.start_scan(self.shows, {1, 2}, library_names=self.libraries)
        job = worker.call_args.kwargs
        job['target'](*job['args'])
        return self.service.scan_progress

    def test_manual_scan_reports_seed_failure_after_checking_independent_franchise(self):
        self.responses['/series/2/extended'] = response(404)
        progress = self.run_manual()

        self.assertEqual(progress['status'], 'error')
        self.assertIn('Second show" (series 2) in Anime (HTTP 404)', progress['error'])
        self.assertEqual(self.saved['last_tv_scan_tvdb'], self.prior)
        self.assertEqual(self.service.last_completed_scan['gaps'], self.prior['gaps'])
        self.assertIn(4, self.service._series_cache)
        self.assertNotIn(2, self.service._series_cache)

        self.responses['/series/2/extended'] = response(200, {'name': 'Second show', 'lists': []})
        self.service._session.get.reset_mock()
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'done')
        self.assertEqual({gap['tvdbId'] for gap in progress['gaps']}, {3, 4})
        self.assertEqual(
            [call.args[0] for call in self.service._session.get.call_args_list],
            ['https://tvdb.invalid/series/2/extended'],
        )

    def test_scheduled_scan_keeps_previous_results_and_suppresses_notification(self):
        self.responses['/series/2/extended'] = response(404)
        self.responses['/lists/10/extended'] = response(503)
        notifications = Mock()
        scheduler = ScheduleService()
        scheduler._app = SimpleNamespace(
            tvdb_service=self.service, tmdb_service=Mock(), plex_service=Mock(),
            notification_service=notifications,
        )
        inventory = {
            show['libraries'][0]: {'shows': [show], 'tvdbIds': [show['tvdbId']]} for show in self.shows
        }
        with patch('app.services.schedule_service.load_scan_library_cache', return_value=(inventory, None)):
            scheduler._run_tv_scan(self.libraries, 'plex')
            self.assertEqual(self.saved['last_tv_scan_tvdb'], self.prior)
            self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'error')
            message = self.saved['scan_history'][0]['message']
            self.assertIn('Failed lookups: 2', message)
            self.assertIn('series 2) in Anime (HTTP 404)', message)
            self.assertIn('franchise list 10 (HTTP 503)', message)
            notifications.notify_scan_results.assert_not_called()
            self.assertNotIn(10, self.service._list_cache)

            self.responses['/series/2/extended'] = response(200, {'name': 'Second show', 'lists': []})
            self.responses['/lists/10/extended'] = response(200, {
                'name': 'Franchise', 'entities': [{'seriesId': 1}],
            })
            scheduler._run_tv_scan(self.libraries, 'plex')

        self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'success')
        self.assertEqual(self.saved['last_tv_scan_tvdb']['gaps'], [])
        notifications.notify_scan_results.assert_called_once_with(0, 0, 'TV, Anime', media_type='tv')

    def test_missing_member_metadata_is_retried_on_next_scan(self):
        self.responses['/series/3/extended'] = requests.Timeout('private request details')
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'error')
        self.assertIn('franchise member series 3 (no response available)', progress['error'])
        self.assertNotIn('private request details', progress['error'])
        self.assertIn(4, self.service._series_cache)
        self.assertNotIn(3, self.service._series_cache)

        self.responses['/series/3/extended'] = response(429)
        progress = self.run_manual()
        self.assertIn('franchise member series 3 (HTTP 429)', progress['error'])
        self.assertEqual(self.saved['last_tv_scan_tvdb'], self.prior)

    def test_invalid_lookup_data_is_distinct_from_absent_optional_translation(self):
        self.service._language = 'fra'
        for path in list(self.responses):
            if path.endswith('/extended'):
                translation = response(200)
                translation.json.side_effect = ValueError('invalid JSON')
                self.responses[path.removesuffix('/extended') + '/translations/fra'] = translation
        self.responses['/series/2/extended'] = response(200)

        progress = self.run_manual()
        self.assertIn('series 2) in Anime (invalid response)', progress['error'])
        self.assertEqual(self.service._series_cache[4]['name'], 'Second missing show')
        self.assertNotIn(2, self.service._series_cache)
