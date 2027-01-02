import copy
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

import requests

from app import create_app
from app.services import config_store, redaction, scan_history
from app.services.log_handler import _redacted_record
from app.services.media_servers import DISCONNECTED_SCAN_SCOPE, scan_scope
from app.services.schedule_service import HISTORY_KEY, LEGACY_LAST_RUN_KEY, ScheduleService


class ErrorRedactionTests(unittest.TestCase):
    def setUp(self):
        self.secret = 'fixture-configured-password'
        self.message = (
            f'Library lookup failed (HTTP 503) for {self.secret}; '
            'Authorization: Bearer fixture-bearer; pin=0123; '
            'GET https://user:fixture-url-password@example.test/path?api_key=fixture-query-key; '
            'webhook_url=https://example.test/api/webhooks/12/fixture-webhook'
        )
        self.markers = (self.secret, 'fixture-bearer', '0123', 'fixture-url-password',
                        'fixture-query-key', 'fixture-webhook')
        self.saved = {}
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'GAPS_HTTP_PASSWORD': ''}))
        self.enterContext(patch.object(redaction, '_configured_secrets', ()))
        # Startup migrates exclusions and refreshes the redactor from the
        # encrypted config. Give both the same private fixture directory.
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder, _cache=None, _fernet=None,
                                         _CONFIG_FILE=os.path.join(folder, 'config.enc'),
                                         _KEY_FILE=os.path.join(folder, '.config.key')))
        config_store.save({'notifications': {'email': {'password': self.secret}}})
        self.enterContext(patch.object(config_store, 'data_dir', return_value=folder))
        self.enterContext(patch.object(config_store, 'get', side_effect=self.get_config))
        self.put = self.enterContext(patch.object(config_store, 'put', side_effect=self.put_config))
        self.enterContext(patch('app.services.log_handler.configure_logging'))
        self.enterContext(patch('app.services.schedule_service.BackgroundScheduler.start'))
        self.app = create_app()
        self.addCleanup(self.app.tmdb_service._movie_db.db.close)
        self.addCleanup(self.app.tvdb_service._disk.close)
        self.client = self.app.test_client()

    def get_config(self, key, default=None):
        return copy.deepcopy(self.saved.get(key, default))

    def put_config(self, key, value):
        self.saved[key] = copy.deepcopy(value)

    def assert_safe_message(self, message):
        for marker in self.markers:
            self.assertNotIn(marker, message)
        self.assertIn('Library lookup failed (HTTP 503)', message)
        self.assertIn('Authorization: [redacted]', message)
        self.assertIn('pin=[redacted]', message)

    def test_api_errors_keep_status_and_successful_plex_oauth_payloads_are_untouched(self):
        with patch.object(self.app.radarr_service, 'get_quality_profiles', side_effect=requests.HTTPError(self.message)):
            response = self.client.get('/api/radarr/profiles')
        self.assertEqual(response.status_code, 502)
        self.assert_safe_message(response.json['error'])

        with patch.object(self.app.plex_service, 'refresh_connection', return_value=(False, self.message, None)):
            response = self.client.post('/api/plex/refresh')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json['connected'])
        self.assert_safe_message(response.json['error'])

        oauth_url = f'https://example.test/link?fixture={self.secret}'
        with patch.object(self.app.plex_service, 'authenticate', return_value=oauth_url):
            response = self.client.post('/api/plex/authenticate')
        self.assertEqual(response.json, {'oauth_url': oauth_url})

    def test_manual_scan_progress_stores_only_redacted_errors(self):
        tracker = self.app.tmdb_service._scan
        token = scan_scope.set(DISCONNECTED_SCAN_SCOPE)
        try:
            generation = tracker.begin(total=1, total_owned=0, libraries=['Movies'])
            self.assertTrue(tracker.fail(generation, self.message))
            stored_error = tracker.snapshot['error']
        finally:
            scan_scope.reset(token)

        self.assert_safe_message(stored_error)
        response = self.client.get('/api/recommendations/scan/progress?summary=true')
        self.assertEqual(response.json['status'], 'error')
        self.assertEqual(response.json['error'], stored_error)

    def test_new_manual_and_scheduled_history_messages_are_redacted_before_saving(self):
        scan_history.record('movie', ['Movies'], 1, 0, status='error', message=self.message)
        ScheduleService._record_last_run('error', ['TV'], message=self.message, media_type='tv')

        manual, scheduled = reversed(self.saved[scan_history.HISTORY_KEY])
        self.assertEqual(manual['trigger'], 'manual')
        self.assertEqual(scheduled['trigger'], 'scheduled')
        self.assert_safe_message(manual['message'])
        self.assertEqual(scheduled['message'], manual['message'])
        self.assertEqual(self.saved[HISTORY_KEY][0]['message'], manual['message'])

    def test_legacy_history_is_redacted_on_read_without_a_storage_rewrite(self):
        self.saved[scan_history.HISTORY_KEY] = [{
            'id': 'old-scan', 'mediaType': 'movie', 'status': 'error', 'message': self.message,
            'gaps': [{'tmdbId': 1, 'name': 'Movie', 'posterUrl': 'https://example.test/poster.jpg'}],
        }]
        self.saved[LEGACY_LAST_RUN_KEY] = {'status': 'skipped', 'message': self.message, 'libraries': ['TV']}
        before = copy.deepcopy(self.saved)

        history = self.client.get('/api/scan-history').json
        self.assert_safe_message(history['history'][0]['message'])
        self.assert_safe_message(history['lastMovie']['message'])
        entry = self.client.get('/api/scan-history/old-scan').json
        self.assert_safe_message(entry['message'])
        self.assertEqual(entry['gaps'], before[scan_history.HISTORY_KEY][0]['gaps'])

        schedule = self.client.get('/api/schedule').json
        self.assert_safe_message(schedule['last_run']['message'])
        self.assert_safe_message(schedule['run_history'][0]['message'])
        self.assertEqual(self.saved, before)
        self.put.assert_not_called()

        schedule = self.client.put('/api/schedule/history', json={'historyLimit': 25}).json
        self.assert_safe_message(schedule['run_history'][0]['message'])
        self.assertEqual(self.saved[HISTORY_KEY], [before[LEGACY_LAST_RUN_KEY]])

    def test_logging_and_repeated_redaction_keep_diagnostics(self):
        for level in (logging.INFO, logging.DEBUG):
            with self.subTest(level=level):
                record = _redacted_record('fixture', level, '', 0, '%s', (self.message,), None)
                message = record.getMessage()
                self.assert_safe_message(message)
                self.assertEqual(redaction.redact_sensitive_text(message), message)
