import copy
import smtplib
import ssl
import unittest
from unittest.mock import patch

from flask import Flask

from app.blueprints.notifications import notifications_bp
from app.services import config_store
from app.services.notification_service import NotificationService
from app.services.secret_fields import MASKED_SECRET


class SmtpNotificationTests(unittest.TestCase):
    def setUp(self):
        self.saved = {'email': {
            'enabled': True,
            'smtp_host': 'mail.test',
            'smtp_port': 587,
            'smtp_security': 'starttls',
            'username': 'fixture-user',
            'password': 'fixture-password',
            'from_addr': 'gaps@example.test',
            'to_addr': 'recipient@example.test',
        }}
        self.enterContext(patch.object(config_store, 'get', side_effect=lambda *_: copy.deepcopy(self.saved)))
        self.put = self.enterContext(patch.object(config_store, 'put', side_effect=self.save_config))
        self.smtp = self.enterContext(patch.object(smtplib, 'SMTP'))
        self.smtp_ssl = self.enterContext(patch.object(smtplib, 'SMTP_SSL'))
        self.service = NotificationService()
        app = Flask(__name__)
        app.register_blueprint(notifications_bp, url_prefix='/api/notifications')
        app.notification_service = self.service
        self.client = app.test_client()

    def save_config(self, key, settings):
        self.assertEqual(key, 'notifications')
        self.saved = settings

    def assert_verified_context(self, context):
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_starttls_is_verified_before_authentication_on_a_custom_port(self):
        self.saved['email']['smtp_port'] = 2525
        response = self.client.post('/api/notifications/email/test')
        self.assertEqual(response.status_code, 200, response.json)
        self.smtp.assert_called_once_with('mail.test', 2525, timeout=10)
        self.smtp_ssl.assert_not_called()
        server = self.smtp.return_value.__enter__.return_value
        self.assert_verified_context(server.starttls.call_args.kwargs['context'])
        self.assertEqual([call[0] for call in server.method_calls], ['starttls', 'login', 'sendmail'])
        server.login.assert_called_once_with('fixture-user', 'fixture-password')

    def test_scheduled_scan_uses_implicit_tls_for_email(self):
        self.saved['email'].update(smtp_port=465, smtp_security='tls')
        self.service.notify_scan_results(0, 0, 'Movies')
        self.smtp.assert_not_called()
        self.assertEqual(self.smtp_ssl.call_args.args, ('mail.test', 465))
        self.assert_verified_context(self.smtp_ssl.call_args.kwargs['context'])
        server = self.smtp_ssl.return_value.__enter__.return_value
        self.assertEqual([call[0] for call in server.method_calls], ['login', 'sendmail'])
        self.assertIn('Subject: GAPS Scan Complete', server.sendmail.call_args.args[2])

    def test_legacy_port_25_relay_stays_unauthenticated_and_plaintext(self):
        email = self.saved['email']
        email.pop('smtp_security')
        email.update(smtp_port=25, username='', password='')
        self.assertEqual(self.service.get_config()['email']['smtp_security'], 'none')
        self.assertTrue(self.service.test('email')[0])
        server = self.smtp.return_value.__enter__.return_value
        self.assertEqual([call[0] for call in server.method_calls], ['sendmail'])
        self.put.assert_not_called()

    def test_legacy_port_25_with_credentials_requires_starttls(self):
        email = self.saved['email']
        email.pop('smtp_security')
        email['smtp_port'] = 25
        self.assertEqual(self.service.get_config()['email']['smtp_security'], 'starttls')
        self.assertTrue(self.service.test('email')[0])
        server = self.smtp.return_value.__enter__.return_value
        self.assertEqual([call[0] for call in server.method_calls], ['starttls', 'login', 'sendmail'])

    def test_explicit_plaintext_relay_is_allowed_on_custom_port_without_credentials(self):
        self.saved['email'].update(smtp_port=2525, smtp_security='none', username='', password='')
        self.assertTrue(self.service.test('email')[0])
        self.smtp.assert_called_once_with('mail.test', 2525, timeout=10)
        server = self.smtp.return_value.__enter__.return_value
        self.assertEqual([call[0] for call in server.method_calls], ['sendmail'])

    def test_failed_starttls_never_authenticates_or_sends(self):
        server = self.smtp.return_value.__enter__.return_value
        for error, message in (
            (smtplib.SMTPNotSupportedError(), 'does not support'),
            (ssl.SSLCertVerificationError('expired certificate'), 'certificate verification failed'),
        ):
            with self.subTest(error=type(error).__name__):
                server.starttls.side_effect = error
                response = self.client.post('/api/notifications/email/test')
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.json['error'])
                server.login.assert_not_called()
                server.sendmail.assert_not_called()
        self.smtp_ssl.assert_not_called()

    def test_plaintext_authentication_is_rejected_at_save_and_send(self):
        response = self.client.post('/api/notifications/email', json={'smtp_security': 'none'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('requires TLS', response.json['error'])
        self.put.assert_not_called()
        self.saved['email']['smtp_security'] = 'none'
        self.assertFalse(self.service.test('email')[0])
        self.smtp.assert_not_called()
        self.smtp_ssl.assert_not_called()

    def test_reuse_is_scoped_to_the_smtp_destination_and_username(self):
        for update in ({'smtp_host': 'other.test'}, {'smtp_port': 465}, {'username': 'other-user'}):
            for credentials in ({}, {'password': MASKED_SECRET}):
                with self.subTest(update=update, credentials=credentials):
                    response = self.client.post('/api/notifications/email', json={**credentials, **update})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('Re-enter', response.json['error'])
        self.put.assert_not_called()

    def test_save_returns_masked_credentials_and_allows_password_renewal(self):
        update = {'smtp_host': ' MAIL.test ', 'username': MASKED_SECRET, 'password': 'new-fixture-password'}
        response = self.client.post('/api/notifications/email', json=update)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['email']['password'], MASKED_SECRET)
        self.assertEqual(response.json['email']['username'], MASKED_SECRET)
        self.assertEqual(self.saved['email']['password'], 'new-fixture-password')
        response = self.client.post('/api/notifications/email', json={
            'smtp_host': 'relay.test', 'smtp_port': 25, 'smtp_security': 'none', 'username': '', 'password': '',
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self.saved['email']['password'], '')

    def test_invalid_port_or_mode_does_not_change_settings(self):
        for update in ({'smtp_port': 0}, {'smtp_port': 65536}, {'smtp_port': 465.5}, {'smtp_security': 'auto'}):
            with self.subTest(update=update):
                response = self.client.post('/api/notifications/email', json=update)
                self.assertEqual(response.status_code, 400)
                self.assertIn('SMTP', response.json['error'])
        self.put.assert_not_called()
