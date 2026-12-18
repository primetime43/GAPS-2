import os
import unittest
from unittest.mock import patch

from flask import Flask

from app.web_access import configure_web_access


def make_client(**env):
    app = Flask(__name__)
    app.add_url_rule('/', view_func=lambda: 'GAPS')
    app.add_url_rule('/api/settings', 'settings', view_func=lambda: 'settings', methods=['GET', 'POST'])
    with patch.dict(os.environ, {'APP_INSTALL_TYPE': '', 'GAPS_BIND_ADDRESS': '', 'GAPS_HTTP_PASSWORD': '', **env}):
        if not env.get('GAPS_BIND_ADDRESS'):
            os.environ.pop('GAPS_BIND_ADDRESS')
        configure_web_access(app)
    return app.test_client()


class WebAccessTests(unittest.TestCase):
    def test_local_ui_and_same_origin_api_work(self):
        client = make_client()
        self.assertEqual(client.get('/').status_code, 200)
        response = client.post('/api/settings', headers={'Sec-Fetch-Site': 'same-origin'})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Access-Control-Allow-Origin', response.headers)

    def test_cross_origin_api_and_untrusted_hosts_are_rejected(self):
        client = make_client()
        self.assertEqual(client.post('/api/settings', headers={'Sec-Fetch-Site': 'cross-site'}).status_code, 403)
        self.assertEqual(client.post('/api/settings', headers={'Origin': 'https://other.invalid'}).status_code, 403)
        self.assertEqual(client.get('/api/settings', base_url='http://other.invalid').status_code, 400)

    def test_optional_password_protects_ui_and_api(self):
        client = make_client(APP_INSTALL_TYPE='docker', GAPS_HTTP_PASSWORD='fixture-password')
        for path in ('/', '/api/settings'):
            response = client.get(path)
            self.assertEqual(response.status_code, 401)
            self.assertIn('Basic', response.headers['WWW-Authenticate'])
            self.assertEqual(client.get(path, auth=('gaps', 'wrong')).status_code, 401)
            self.assertEqual(client.get(path, auth=('gaps', 'fixture-password')).status_code, 200)

    def test_docker_allows_lan_without_a_password(self):
        lan_url = 'http://nas:4277'
        for bind_address in ('', '0.0.0.0'):
            with self.subTest(bind_address=bind_address):
                client = make_client(APP_INSTALL_TYPE='docker', GAPS_BIND_ADDRESS=bind_address)
                self.assertEqual(client.get('/', base_url=lan_url).status_code, 200)
                self.assertEqual(client.post('/api/settings', base_url=lan_url,
                                             headers={'Origin': lan_url}).status_code, 200)
                self.assertEqual(client.post('/api/settings', base_url=lan_url,
                                             headers={'Origin': 'https://other.invalid'}).status_code, 403)

    def test_docker_loopback_binding_keeps_local_host_validation(self):
        client = make_client(APP_INSTALL_TYPE='docker', GAPS_BIND_ADDRESS='127.0.0.1')
        self.assertEqual(client.get('/').status_code, 200)
        self.assertEqual(client.get('/', base_url='http://nas:4277').status_code, 400)
