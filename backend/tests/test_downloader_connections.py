import unittest
from unittest.mock import Mock, patch

import requests
from flask import Flask

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.blueprints.radarr import radarr_bp
from app.blueprints.sonarr import sonarr_bp
from app.services import config_store
from app.services.radarr_service import RadarrService
from app.services.secret_fields import MASKED_SECRET
from app.services.sonarr_service import SonarrService
from app.services.tvdb_service import TvdbService


class DownloaderConnectionTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.radarr_service = RadarrService()
        self.app.sonarr_service = SonarrService()
        self.app.register_blueprint(radarr_bp, url_prefix='/radarr')
        self.app.register_blueprint(sonarr_bp, url_prefix='/sonarr')
        self.client = self.app.test_client()
        self.saved = {name: {'url': 'https://media.test/proxy', 'api_key': f'{name}-fixture-key'}
                      for name in ('radarr', 'sonarr')}
        self.enterContext(patch.object(config_store, 'get', side_effect=self.saved.get))
        self.put = self.enterContext(patch.object(config_store, 'put', side_effect=self.saved.__setitem__))
        self.request = self.enterContext(patch.object(requests, 'request'))

    def test_saved_key_is_reused_at_an_equivalent_reverse_proxy_url(self):
        self.request.return_value = Mock(status_code=200, json=Mock(return_value={'version': '5.0'}))
        for name in self.saved:
            with self.subTest(downloader=name):
                data = {'url': ' https://MEDIA.test:443/proxy/api/v3/ ', 'api_key': MASKED_SECRET}
                result = self.client.post(f'/{name}/test', json=data)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(self.request.call_args.args, ('GET', 'https://media.test/proxy/api/v3/system/status'))
                self.assertEqual(self.request.call_args.kwargs['headers'], {'X-Api-Key': f'{name}-fixture-key'})
                self.assertIs(self.request.call_args.kwargs['allow_redirects'], False)
                result = self.client.post(f'/{name}/config', json=data)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(result.json['api_key'], MASKED_SECRET)
                self.assertEqual(self.saved[name]['url'], 'https://media.test/proxy')
                self.assertEqual(self.saved[name]['api_key'], f'{name}-fixture-key')

    def test_masked_key_requires_the_same_scheme_host_port_and_base_path(self):
        for name in self.saved:
            for destination in ('http://media.test/proxy', 'https://other.test/proxy',
                                'https://media.test:8443/proxy', 'https://media.test/other'):
                with self.subTest(downloader=name, url=destination):
                    data = {'url': destination, 'api_key': MASKED_SECRET}
                    for route in ('test', 'config'):
                        result = self.client.post(f'/{name}/{route}', json=data)
                        self.assertEqual(result.status_code, 400)
                        self.assertIn('Enter the API key', result.json['error'])
        self.request.assert_not_called()
        self.put.assert_not_called()

    def test_explicit_replacement_key_works_with_local_http_and_a_custom_port(self):
        self.request.return_value = Mock(status_code=200, json=Mock(return_value={'version': '5.0'}))
        for name in self.saved:
            with self.subTest(downloader=name):
                data = {'url': 'http://api:8989/custom', 'api_key': 'replacement-fixture-key'}
                result = self.client.post(f'/{name}/test', json=data)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(self.request.call_args.args, ('GET', 'http://api:8989/custom/api/v3/system/status'))
                self.assertEqual(self.request.call_args.kwargs['headers'], {'X-Api-Key': 'replacement-fixture-key'})
                self.assertEqual(self.client.post(f'/{name}/config', json=data).status_code, 200)
                self.assertEqual(self.saved[name]['api_key'], 'replacement-fixture-key')

    def test_existing_base_path_ending_in_api_remains_part_of_the_destination(self):
        self.saved['sonarr']['url'] = 'http://api/proxy/api'
        self.request.return_value = Mock(status_code=200, json=Mock(return_value={'version': '4.0'}))
        result = self.client.post('/sonarr/test', json={'url': 'http://api/proxy/api', 'api_key': MASKED_SECRET})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.request.call_args.args, ('GET', 'http://api/proxy/api/api/v3/system/status'))
        result = self.client.post('/sonarr/config', json={'url': 'http://api/proxy', 'api_key': MASKED_SECRET})
        self.assertEqual(result.status_code, 400)
        self.put.assert_not_called()

    def test_authenticated_requests_reject_redirect_responses(self):
        for name in self.saved:
            for method in ('GET', 'POST'):
                with self.subTest(downloader=name, method=method):
                    self.request.reset_mock(return_value=True)
                    self.request.return_value = Mock(status_code=307)
                    service = getattr(self.app, f'{name}_service')
                    with self.assertRaisesRegex(requests.HTTPError, 'redirect.*307'):
                        service._request(method, 'https://media.test/proxy/api/v3/fixture', 'fixture-key')
                    self.request.assert_called_once_with(
                        method, 'https://media.test/proxy/api/v3/fixture',
                        headers={'X-Api-Key': 'fixture-key'}, timeout=10, allow_redirects=False,
                    )


class TvdbRedirectTests(unittest.TestCase):
    def setUp(self):
        self.service = TvdbService.__new__(TvdbService)
        self.service._base_url = 'https://tvdb.test/v4'
        self.service._session = Mock()
        self.service._get_token = Mock(return_value='fixture-token')

    def test_login_rejects_redirect_without_reading_response_body(self):
        response = self.service._session.post.return_value = Mock(status_code=308)
        connected, error = self.service.test_connection('fixture-key', 'fixture-pin')
        self.assertFalse(connected)
        self.assertIn('redirect', error)
        self.service._session.post.assert_called_once_with(
            'https://tvdb.test/v4/login', json={'apikey': 'fixture-key', 'pin': 'fixture-pin'},
            timeout=15, allow_redirects=False,
        )
        response.json.assert_not_called()

    @expected_logs('app.services.tvdb_service', 'TheTVDB returned an unexpected redirect (HTTP 307).')
    def test_metadata_request_rejects_redirect_and_keeps_401_retry(self):
        self.service._session.get.side_effect = [Mock(status_code=307), Mock(status_code=401), Mock(status_code=200)]
        self.assertIsNone(self.service._request('/series/1/extended'))
        self.service._get_token.assert_called_once_with()
        self.assertEqual(self.service._request('/series/1/extended').status_code, 200)
        self.service._get_token.assert_called_with(force=True)
        for call in self.service._session.get.call_args_list:
            self.assertIs(call.kwargs['allow_redirects'], False)
