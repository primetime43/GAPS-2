import unittest
from unittest.mock import Mock, patch

from flask import Flask

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.blueprints.plex import plex_bp
from app.services.plex_service import PLEX_CLIENT_HEADERS, PlexService
from plexapi import BASE_HEADERS


class PlexLinkingTests(unittest.TestCase):
    def setUp(self):
        reader = patch('app.services.plex_service.config_store.get', return_value={})
        reader.start()
        self.addCleanup(reader.stop)
        writer = patch('app.services.plex_service.config_store.put')
        self.persist = writer.start()
        self.addCleanup(writer.stop)
        self.service = PlexService()
        self.service._token = 'test-token'
        self.service._resources = {'NAS': {'connections': [{'uri': 'http://nas:32400', 'local': True}]}}
        self.server = Mock(_baseurl='http://nas:32400')
        self.server.library.sections.return_value = [
            Mock(title='Movies', type='movie'), Mock(title='TV Shows', type='show'),
            Mock(title='Music', type='artist'),
        ]

    @patch('app.services.plex_service.PlexServer')
    def test_selected_connection_discovers_all_library_types(self, direct):
        direct.return_value = self.server
        self.service._server_conn = Mock()
        self.service._server_conn_name = 'NAS'
        libraries, token, error = self.service.fetch_libraries('NAS', 'http://nas:32400')
        direct.assert_called_once_with('http://nas:32400', 'test-token', timeout=30)
        self.assertEqual([lib['type'] for lib in libraries], ['movie', 'show', 'artist'])
        self.assertEqual(token, 'test-token')
        self.assertIsNone(error)

    def test_plex_requests_identify_as_gaps_2(self):
        self.assertEqual(BASE_HEADERS['X-Plex-Product'], 'GAPS 2')
        self.assertEqual(BASE_HEADERS['X-Plex-Device-Name'], 'GAPS 2')
        self.assertEqual(BASE_HEADERS['X-Plex-Version'], PLEX_CLIENT_HEADERS['X-Plex-Version'])

    @patch('app.services.plex_service.MyPlexPinLogin')
    def test_oauth_uses_gaps_2_client_headers(self, pin_login):
        pin_login.return_value.oauthUrl.return_value = 'https://plex.tv/link'

        self.assertEqual(self.service.authenticate(), 'https://plex.tv/link')

        pin_login.assert_called_once_with(oauth=True, headers=PLEX_CLIENT_HEADERS)

    @patch('app.services.plex_service.PlexServer')
    def test_unlisted_connection_is_rejected(self, direct):
        libraries, _, error = self.service.fetch_libraries('NAS', 'http://other:32400')
        self.assertIsNone(libraries)
        self.assertIn('listed', error)
        direct.assert_not_called()

    def test_offline_server_does_not_claim_saved_libraries_are_live(self):
        self.service._active_server = {'server': 'NAS', 'libraries': [{'title': 'Old TV', 'type': 'show'}]}
        self.service._get_server = Mock(return_value=None)
        self.assertEqual(self.service.fetch_libraries('NAS'), (None, None, 'Server not found'))

    @expected_logs('app.services.plex_service', "Could not load Plex libraries for 'NAS': Forbidden")
    def test_library_access_error_is_a_failed_connection(self):
        self.service._get_server = Mock(return_value=self.server)
        self.server.library.sections.side_effect = RuntimeError('Forbidden')
        libraries, token, error = self.service.fetch_libraries('NAS')
        self.assertIsNone(libraries)
        self.assertIsNone(token)
        self.assertIn('Could not load libraries', error)
        self.assertIsNone(self.service._server_conn)

    def test_auto_connection_saves_the_working_url_and_tv_libraries(self):
        self.service._get_server = Mock(return_value=self.server)
        libraries, token, _ = self.service.fetch_libraries('NAS')
        self.assertEqual(self.service.save_active_server('NAS', token, libraries), (True, None))
        saved = self.persist.call_args.args[1]['active_server']
        self.assertEqual(saved['serverUrl'], 'http://nas:32400')
        self.assertIn({'title': 'TV Shows', 'type': 'show'}, saved['libraries'])

    def test_refresh_persists_new_tv_libraries(self):
        self.service._active_server = {'server': 'NAS', 'libraries': []}
        self.service._get_server = Mock(return_value=self.server)
        ok, error, libraries = self.service.refresh_connection()
        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertEqual(libraries, self.persist.call_args.args[1]['active_server']['libraries'])
        self.assertIn({'title': 'TV Shows', 'type': 'show'}, libraries)

    @patch('app.services.plex_service.config_store.remove')
    @patch('app.services.plex_service.MyPlexPinLogin')
    def test_explicit_removal_clears_login_and_allows_fresh_oauth(self, pin_login, remove):
        self.service._active_server = {'server': 'NAS', 'token': 'test-token'}
        self.service._pin = Mock(token='test-token')
        self.service._preview = ('NAS', 'test-token', 'http://nas:32400')
        self.service._server_conn = self.server
        self.service._server_conn_name = 'NAS'
        self.service._movies_cache = {'Movies': {'movies': []}}
        self.service._shows_cache = {'TV Shows': {'shows': []}}
        app = Flask(__name__)
        app.plex_service = self.service
        app.register_blueprint(plex_bp, url_prefix='/api/plex')
        client = app.test_client()

        self.assertEqual(client.delete('/api/plex/active-server').json, {'result': 'Success'})
        remove.assert_called_once_with('plex')
        self.persist.assert_not_called()
        self.assertIsNone(self.service.get_active_server())
        self.assertIsNone(self.service._pin)
        self.assertIsNone(self.service._token)
        self.assertIsNone(self.service._preview)
        self.assertIsNone(self.service._server_conn)
        self.assertIsNone(self.service._server_conn_name)
        self.assertEqual(self.service._resources, {})
        self.assertEqual(self.service.movies_cache, {})
        self.assertEqual(self.service.shows_cache, {})
        self.assertEqual(client.get('/api/plex/check-login').json, {'authenticated': False})
        self.assertEqual(client.post('/api/plex/save-data', json={'server': 'NAS'}).status_code, 400)

        pin_login.return_value.oauthUrl.return_value = 'https://plex.tv/link'
        pin_login.return_value.token = 'new-fixture-token'
        self.assertEqual(client.post('/api/plex/authenticate').json, {'oauth_url': 'https://plex.tv/link'})
        self.assertEqual(client.get('/api/plex/check-login').json, {'authenticated': True})

        resource = Mock(owned=True, provides=['server'], connections=[Mock(uri='http://new-nas:32400', local=True)])
        resource.name = 'New NAS'
        with patch('app.services.plex_service.MyPlexAccount') as account:
            account.return_value.resources.return_value = [resource]
            self.assertEqual(client.post('/api/plex/fetch-servers').json['servers'], ['New NAS'])
            account.assert_called_once_with(token='new-fixture-token')
        self.server._baseurl = 'http://new-nas:32400'
        with patch('app.services.plex_service.PlexServer', return_value=self.server) as direct:
            response = client.get('/api/plex/libraries/New%20NAS', query_string={'serverUrl': self.server._baseurl})
            direct.assert_called_once_with(self.server._baseurl, 'new-fixture-token', timeout=30)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.post('/api/plex/save-data', json={
            'server': 'New NAS', 'libraries': response.json['libraries'],
        }).status_code, 200)
        self.assertEqual(self.service.get_active_server()['token'], 'new-fixture-token')

    @patch('app.services.plex_service.config_store.remove', side_effect=OSError('disk unavailable'))
    def test_failed_removal_keeps_the_current_connection(self, remove):
        active = {'server': 'NAS', 'token': 'test-token'}
        self.service._active_server = active
        self.service._pin = Mock(token='test-token')
        with self.assertRaises(OSError):
            self.service.remove_active_server()
        remove.assert_called_once_with('plex')
        self.assertIs(self.service.get_active_server(), active)
        self.assertTrue(self.service.check_login())

    @patch('app.services.plex_service.config_store.remove')
    @patch('app.services.plex_service.MyPlexAccount')
    def test_discovery_finishing_after_removal_cannot_restore_cached_resources(self, account, remove):
        resource = Mock(owned=True, provides=['server'], connections=[Mock(uri='http://nas:32400', local=True)])
        resource.name = 'NAS'

        def finish_discovery():
            self.service.remove_active_server()
            return [resource]

        account.return_value.resources.side_effect = finish_discovery
        self.assertEqual(self.service.fetch_servers(), ([], None))
        self.assertEqual(self.service.get_connections('NAS'), [])
        self.assertIsNone(self.service._token)
        remove.assert_called_once_with('plex')

    @patch('app.services.plex_service.config_store.remove')
    @patch('app.services.plex_service.PlexServer')
    def test_preview_and_refresh_finishing_after_removal_discard_their_results(self, direct, remove):
        direct.return_value = self.server
        for refresh in (False, True):
            with self.subTest(refresh=refresh):
                self.service._active_server = {'server': 'NAS', 'token': 'test-token', 'serverUrl': self.server._baseurl}
                self.service._token = 'test-token'
                self.service._resources = {'NAS': {'connections': [{'uri': self.server._baseurl, 'local': True}]}}

                def finish_loading():
                    self.service.remove_active_server()
                    return []

                self.server.library.sections.side_effect = finish_loading
                if refresh:
                    self.assertEqual(self.service.refresh_connection(), (False, 'Media connection changed.', None))
                else:
                    self.assertEqual(self.service.fetch_libraries('NAS', self.server._baseurl),
                                     (None, None, 'Media connection changed.'))
                self.assertIsNone(self.service._preview)
                self.assertIsNone(self.service._server_conn)
                self.assertIsNone(self.service.get_active_server())
        self.persist.assert_not_called()
        self.assertEqual(remove.call_count, 2)

    def test_route_passes_selected_connection_and_rejects_empty_save(self):
        app = Flask(__name__)
        app.plex_service = self.service
        app.register_blueprint(plex_bp, url_prefix='/api/plex')
        self.service.fetch_libraries = Mock(return_value=([], 'test-token', None))
        client = app.test_client()
        response = client.get('/api/plex/libraries/NAS', query_string={'serverUrl': 'http://nas:32400'})
        self.assertEqual(response.status_code, 200)
        self.service.fetch_libraries.assert_called_once_with('NAS', 'http://nas:32400')
        self.assertEqual(client.post('/api/plex/save-data', json={}).status_code, 400)
        self.persist.assert_not_called()


if __name__ == '__main__':
    unittest.main()
