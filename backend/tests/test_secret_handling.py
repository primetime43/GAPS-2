import logging
from unittest import TestCase
from unittest.mock import Mock

from flask import Flask

from app.blueprints.notifications import notifications_bp
from app.blueprints.tmdb import tmdb_bp
from app.services.log_handler import _redacted_record
from app.services.secret_fields import MASKED_SECRET


class SecretHandlingTests(TestCase):
    def test_redacts_http_logs_and_exception_text_at_debug_level(self):
        marker = 'synthetic-secret'
        log = _redacted_record('urllib3', logging.DEBUG, '', 0, 'GET %s', (f'/config?api_key={marker}',), None)
        self.assertNotIn(marker, log.getMessage())
        self.assertIn('GET /config', log.getMessage())
        try:
            raise ValueError(f'Could not request https://example.test/token/{marker}')
        except ValueError as error:
            exc = (type(error), error, error.__traceback__)
            log = _redacted_record('example', logging.DEBUG, '', 0, 'Authorization: Bearer %s', (marker,), exc)
        output = logging.Formatter().format(log)
        self.assertNotIn(marker, output)
        self.assertIn('ValueError', output)

    def test_status_masks_saved_credentials_and_round_trips_configuration(self):
        app = Flask(__name__)
        app.register_blueprint(tmdb_bp, url_prefix='/api/tmdb')
        app.register_blueprint(notifications_bp, url_prefix='/api/notifications')
        app.tmdb_service = Mock(api_key='synthetic-tmdb-key')
        app.notification_service = Mock()
        app.notification_service.get_config.return_value = {
            'discord': {'enabled': True, 'webhook_url': 'synthetic-discord-url'},
            'telegram': {'enabled': True, 'bot_token': 'synthetic-bot-token'},
            'email': {'enabled': True, 'username': 'synthetic-username', 'password': 'synthetic-password'},
        }
        app.notification_service.save_config.return_value = {
            'enabled': False, 'username': 'synthetic-username', 'password': 'synthetic-password',
        }
        client = app.test_client()
        self.assertEqual(client.get('/api/tmdb/status').json, {'hasKey': True})
        response = client.get('/api/notifications')
        self.assertNotIn(b'synthetic-', response.data)
        config = response.json['email']
        config['enabled'] = False
        response = client.post('/api/notifications/email', json=config)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'synthetic-', response.data)
        app.notification_service.save_config.assert_called_once_with(
            'email', {'enabled': False, 'username': MASKED_SECRET, 'password': MASKED_SECRET},
        )
