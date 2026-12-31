import tempfile
import unittest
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
        self.addCleanup(self.service._disk.close)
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

    def run_scheduled(self, notifications):
        scheduler = ScheduleService()
        scheduler._app = SimpleNamespace(
            tvdb_service=self.service, tmdb_service=Mock(), plex_service=Mock(),
            notification_service=notifications,
        )
        inventory = {
            library: {
                'shows': [show for show in self.shows if library in show['libraries']],
                'tvdbIds': [show['tvdbId'] for show in self.shows if library in show['libraries']],
            }
            for library in self.libraries
        }
        with patch('app.services.schedule_service.load_scan_library_cache', return_value=(inventory, None)):
            scheduler._run_tv_scan(self.libraries, 'plex')

    def test_manual_scan_publishes_independent_results_on_consecutive_seed_failures(self):
        self.responses['/series/2/extended'] = response(404)
        for _ in range(2):
            progress = self.run_manual()
            self.assertEqual(progress['status'], 'done')
            self.assertIn('1 of 2 shows checked, 1 unchecked', progress['scan_warning'])
            self.assertIn('Second show" (series 2) in Anime (HTTP 404)', progress['scan_warning'])
            self.assertEqual({gap['tvdbId'] for gap in progress['gaps']}, {3, 4})
            self.assertEqual(self.saved['last_tv_scan_tvdb']['last_verified'], self.prior)
            self.assertEqual(self.saved['scan_history'][0]['status'], 'partial')
        reloaded = TvdbService('https://tvdb.invalid')
        self.addCleanup(reloaded._session.close)
        self.addCleanup(reloaded._disk.close)
        restored = reloaded.last_completed_scan
        self.assertEqual(restored['scan_warning'], progress['scan_warning'])
        self.assertEqual(restored['gaps'], progress['gaps'])
        self.assertIn(4, self.service._series_cache)
        self.assertNotIn(2, self.service._series_cache)

        self.responses['/series/2/extended'] = response(200, {'name': 'Second show', 'lists': []})
        self.service._session.get.reset_mock()
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'done')
        self.assertEqual(progress['scan_warning'], '')
        self.assertNotIn('last_verified', self.saved['last_tv_scan_tvdb'])
        self.assertEqual({gap['tvdbId'] for gap in progress['gaps']}, {3, 4})
        self.assertEqual(
            [call.args[0] for call in self.service._session.get.call_args_list],
            ['https://tvdb.invalid/series/2/extended'],
        )

    def test_scheduled_partial_scan_preserves_ownership_and_reports_warnings(self):
        self.responses['/series/2/extended'] = response(404)
        self.responses['/lists/10/extended'] = response(200, {
            'name': 'Franchise', 'entities': [{'seriesId': sid} for sid in (1, 2, 3, 4)],
        })
        notifications = NotificationService()
        notifications.get_config = Mock(return_value={'email': {'enabled': True}, 'discord': {}, 'telegram': {}})
        notifications.notify = Mock(return_value=(True, ''))

        for ignored in ([], [3, 4]):
            self.saved['ignored_shows'] = ignored
            self.run_scheduled(notifications)
            self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'partial')
            snapshot = self.saved['last_tv_scan_tvdb']
            self.assertEqual(snapshot['last_verified'], self.prior)
            self.assertEqual({gap['tvdbId'] for gap in snapshot['gaps'] if not gap['owned']}, {3, 4})
            self.assertTrue(all(gap['libraries'] == ['Anime', 'TV'] for gap in snapshot['gaps']))
        subject, message = notifications.notify.call_args.args[1:]
        self.assertIn('Warnings', subject)
        self.assertIn('TV franchise scan', message)
        self.assertIn('Shows that could not be checked: 1', message)
        self.assertIn('Verified missing shows matching notification filters: 0', message)
        self.assertNotIn('library is complete', message)

    @expected_logs(
        'app.services.schedule_service',
        'Scheduled TV scan failed for *: TheTVDB could not verify any franchises. *HTTP 503*HTTP 404*',
    )
    def test_scheduled_scan_keeps_previous_results_when_no_coverage_is_available(self):
        self.responses['/series/2/extended'] = response(404)
        self.responses['/lists/10/extended'] = response(503)
        notifications = Mock()
        self.run_scheduled(notifications)
        self.assertEqual(self.saved['last_tv_scan_tvdb'], self.prior)
        self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'error')
        message = self.saved['scan_history'][0]['message']
        self.assertIn('could not verify any franchises', message)
        self.assertIn('series 2) in Anime (HTTP 404)', message)
        self.assertIn('franchise list 10 "Unknown franchise" in TV (HTTP 503)', message)
        notifications.notify_scan_results.assert_not_called()
        self.assertNotIn(10, self.service._list_cache)

        self.responses['/series/2/extended'] = response(200, {'name': 'Second show', 'lists': []})
        self.responses['/lists/10/extended'] = response(200, {
            'name': 'Franchise', 'entities': [{'seriesId': 1}],
        })
        self.run_scheduled(notifications)

        self.assertEqual(self.saved['schedule_run_history'][0]['status'], 'success')
        self.assertEqual(self.saved['last_tv_scan_tvdb']['gaps'], [])
        notifications.notify_scan_results.assert_called_once_with(0, 0, 'TV, Anime', media_type='tv')

    @expected_logs('app.services.tvdb_service', 'TheTVDB request to /series/3/extended failed (Timeout)')
    def test_missing_member_metadata_is_retried_on_next_scan(self):
        self.responses['/series/3/extended'] = requests.Timeout('private request details')
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'done')
        self.assertEqual([gap['tvdbId'] for gap in progress['gaps']], [4])
        self.assertIn('franchise member series 3 in "Unknown franchise" (list 10) in TV (request timed out)', progress['scan_warning'])
        self.assertNotIn('private request details', progress['scan_warning'])
        self.assertIn(4, self.service._series_cache)
        self.assertNotIn(3, self.service._series_cache)

        self.responses['/series/3/extended'] = response(429)
        progress = self.run_manual()
        self.assertIn('HTTP 429', progress['scan_warning'])
        self.assertEqual([gap['tvdbId'] for gap in progress['gaps']], [4])
        self.assertEqual(self.saved['last_tv_scan_tvdb']['last_verified'], self.prior)

    def test_failed_franchise_list_leaves_independent_franchise_results_available(self):
        self.responses['/series/1/extended'] = response(200, {
            'name': 'First show', 'lists': [{'id': 10, 'name': 'First franchise', 'isOfficial': True}],
        })
        self.responses['/series/2/extended'] = response(200, {
            'name': 'Second show', 'lists': [{'id': 20, 'name': 'Second franchise', 'isOfficial': True}],
        })
        self.responses['/lists/10/extended'] = response(503)
        self.responses['/lists/20/extended'] = response(200, {
            'name': 'Second franchise', 'entities': [{'seriesId': 2}, {'seriesId': 4}],
        })
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'done')
        self.assertIn('franchise list 10 "First franchise" in TV (HTTP 503)', progress['scan_warning'])
        self.assertEqual([(gap['tvdbId'], gap['libraries']) for gap in progress['gaps']], [(4, ['Anime'])])
        self.assertNotIn(10, self.service._list_cache)

    @expected_logs('app.services.tvdb_service', 'TheTVDB denied the scan. *owned show "Second show"* (HTTP 401).')
    def test_authentication_failure_aborts_even_when_another_show_has_valid_data(self):
        self.responses['/series/2/extended'] = response(401)
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'error')
        self.assertIn('Check the TheTVDB credentials', progress['error'])
        self.assertIn('HTTP 401', progress['error'])
        self.assertEqual(self.saved['last_tv_scan_tvdb'], self.prior)
        self.assertEqual(self.saved['scan_history'][0]['status'], 'error')

    def test_partial_scan_preserves_a_legacy_verified_snapshot(self):
        self.saved['last_tv_scan'] = self.saved.pop('last_tv_scan_tvdb')
        self.responses['/series/2/extended'] = response(404)
        progress = self.run_manual()
        self.assertEqual(progress['status'], 'done')
        self.assertEqual(self.saved['last_tv_scan_tvdb']['last_verified'], self.prior)

    def test_cancelled_partial_scan_keeps_the_last_verified_results(self):
        get = self.service._session.get.side_effect

        def cancel_on_failed_lookup(url, **kwargs):
            if url.endswith('/series/2/extended'):
                self.service.cancel_scan()
                return response(404)
            return get(url, **kwargs)

        self.service._session.get.side_effect = cancel_on_failed_lookup
        self.assertEqual(self.run_manual()['status'], 'cancelled')
        self.assertEqual(self.saved['last_tv_scan_tvdb'], self.prior)
        self.assertNotIn('scan_history', self.saved)

    def test_invalid_lookup_data_is_distinct_from_absent_optional_translation(self):
        self.service._language = 'fra'
        for path in list(self.responses):
            if path.endswith('/extended'):
                translation = response(200)
                translation.json.side_effect = ValueError('invalid JSON')
                self.responses[path.removesuffix('/extended') + '/translations/fra'] = translation
        self.responses['/series/2/extended'] = response(200)

        progress = self.run_manual()
        self.assertIn('series 2) in Anime (invalid response)', progress['scan_warning'])
        self.assertEqual(self.service._series_cache[4]['name'], 'Second missing show')
        self.assertNotIn(2, self.service._series_cache)
