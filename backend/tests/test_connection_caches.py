from xml.etree import ElementTree as ET
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask

from app.blueprints.jellyfin import jellyfin_bp
from app.blueprints.emby import emby_bp
from app.blueprints.libraries import libraries_bp, _image_cache
from app.services.jellyfin_service import JellyfinService
from app.services.emby_service import EmbyService
from app.services.plex_service import PlexService
from app.services.media_servers import active_scan_scope, load_scan_library_cache, scan_scope


class ConnectionCacheTests(unittest.TestCase):
    def setUp(self):
        for name in ('get', 'put'):
            patcher = patch(f'app.services.config_store.{name}', return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)

    def seed(self, service):
        service._movies_cache = {'Movies': {'movies': [{'name': 'Old movie'}]}}
        service._shows_cache = {'TV': {'shows': [{'name': 'Old show'}]}}

    def test_scan_rejects_inventory_if_the_account_changes_during_loading(self):
        service = Mock()
        service.get_active_server.return_value = {'server': 'Same server', 'token': 'first-test-account'}
        app = SimpleNamespace(plex_service=service)
        token = scan_scope.set(active_scan_scope(app, 'plex'))
        self.addCleanup(scan_scope.reset, token)

        def switch_account(*args, **kwargs):
            service.get_active_server.return_value = {'server': 'Same server', 'token': 'second-test-account'}
            return {'movies': [], 'tmdbIds': []}, None

        service.get_movie_inventory.side_effect = switch_account
        inventory, error = load_scan_library_cache(app, 'plex', ['Movies'], 'movie')
        self.assertIsNone(inventory)
        self.assertIn('connection changed', error)

    def test_overlapping_scans_keep_each_library_they_loaded(self):
        for media_type, id_field in (('movie', 'tmdbIds'), ('tv', 'tvdbIds')):
            for second_libraries in (['C'], ['A', 'C']):
                with self.subTest(media_type=media_type, second_libraries=second_libraries):
                    service = PlexService()
                    service._active_server = {'server': 'Server', 'token': 'test-token'}
                    app = SimpleNamespace(plex_service=service)
                    loading_b, resume_b = threading.Event(), threading.Event()
                    ids = {'A': 1, 'B': 2, 'C': 3}
                    fetched = []

                    def section(name):
                        if name == 'B':
                            loading_b.set()
                            self.assertTrue(resume_b.wait(5))
                        item_id = 4 if name == 'A' and name in fetched else ids[name]
                        fetched.append(name)
                        item = SimpleNamespace(title=name, year=2020, thumb=None, ratingKey=item_id,
                                               guids=[SimpleNamespace(id=f'tmdb://{item_id}'),
                                                      SimpleNamespace(id=f'tvdb://{item_id}')])
                        return Mock(search=Mock(return_value=[item]), findItems=Mock(return_value=[item]))

                    server = Mock()
                    server.library.section.side_effect = section
                    server.query.return_value = ET.fromstring('<MediaContainer totalSize="1"><Video/></MediaContainer>')
                    with patch.object(service, '_get_server', return_value=server), ThreadPoolExecutor(2) as pool:
                        first = pool.submit(load_scan_library_cache, app, 'plex', ['A', 'B'], media_type)
                        try:
                            self.assertTrue(loading_b.wait(5))
                            second = pool.submit(load_scan_library_cache, app, 'plex', second_libraries, media_type)
                            second_inventory, second_error = second.result(timeout=5)
                        finally:
                            resume_b.set()
                        first_inventory, first_error = first.result(timeout=5)

                    self.assertIsNone(first_error)
                    self.assertIsNone(second_error)
                    self.assertEqual([first_inventory[name].get(id_field) for name in ('A', 'B')], [[1], [2]])
                    self.assertEqual([second_inventory[name].get(id_field) for name in second_libraries],
                                     [[4 if name == 'A' else ids[name]] for name in second_libraries])
                    self.assertEqual(server.library.section.call_count, 2 + len(second_libraries))

    def test_item_server_scans_refresh_selected_libraries_and_keep_other_cache_entries(self):
        for source, cls in (('jellyfin', JellyfinService), ('emby', EmbyService)):
            with self.subTest(source=source):
                service = cls()
                service.save_active_server('http://server.test', 'test-token', 'Server')
                app = SimpleNamespace(**{f'{source}_service': service})
                service._libraries_cache = [{'id': 'movies', 'title': 'Movies'}, {'id': 'tv', 'title': 'TV'}]
                service._movies_cache = {'Movies': {'movies': [{}]}, 'Other': {'movies': [{}]}}
                service._shows_cache = {'TV': {'shows': [{}]}, 'Other': {'shows': [{}]}}
                with patch.object(service, '_fetch_all_items', return_value=([], None)) as fetch:
                    movies, movie_error = load_scan_library_cache(app, source, ['Movies'], 'movie')
                    shows, show_error = load_scan_library_cache(app, source, ['TV'], 'tv')
                self.assertIsNone(movie_error)
                self.assertIsNone(show_error)
                self.assertEqual(movies, {'Movies': {'movies': [], 'tmdbIds': []}})
                self.assertEqual(shows, {'TV': {'shows': [], 'tmdbIds': [], 'tvdbIds': []}})
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(service.movies_cache['Movies'], movies['Movies'])
                self.assertEqual(service.shows_cache['TV'], shows['TV'])
                self.assertIn('Other', service.movies_cache)
                self.assertIn('Other', service.shows_cache)

    def test_saving_any_media_server_invalidates_owned_library_caches(self):
        for cls in (JellyfinService, EmbyService, PlexService):
            with self.subTest(server=cls.__name__):
                service = cls()
                self.seed(service)
                if cls is PlexService:
                    service._server_conn = Mock()
                    service.save_active_server('New', 'key', [], 'http://new.test')
                    self.assertIsNone(service._server_conn)
                else:
                    service._user_id = 'old-user'
                    service.save_active_server('http://new.test', 'key', 'New', [])
                    self.assertIsNone(service._user_id)
                self.assertEqual(service.movies_cache, {})
                self.assertEqual(service.shows_cache, {})

    def test_preview_without_user_discovery_leaves_the_saved_connection_in_place(self):
        for cls in (JellyfinService, EmbyService):
            with self.subTest(server=cls.__name__), patch('requests.get', return_value=Mock(status_code=403)):
                service = cls()
                self.seed(service)
                service._server_url = 'http://old.test'
                service._api_key = 'old-key'
                service._user_id = 'old-user'
                service.test_connection = Mock(return_value=(True, 'New'))
                service._read_libraries = Mock(return_value=([], None))
                self.assertEqual(service.preview_connection('http://new.test', 'key'), ('New', [], None))
                self.assertEqual(service.connection_snapshot().user_id, 'old-user')
                self.assertTrue(service.movies_cache)
                self.assertTrue(service.shows_cache)
                service.save_active_server('http://new.test', 'key', 'New')
                self.assertIsNone(service._user_id)
                self.assertEqual(service.movies_cache, {})
                self.assertEqual(service.shows_cache, {})

    @patch('app.services.plex_service.PlexServer')
    @patch('app.services.plex_service.MyPlexAccount')
    def test_plex_selection_does_not_connect_to_the_previous_servers_url(self, account, direct):
        service = PlexService()
        service._token = 'key'
        service._active_server = {'server': 'Old', 'serverUrl': 'http://old.test', 'libraries': ['Old library']}
        new_server = Mock(_baseurl='http://new.test')
        account.return_value.resource.return_value.connect.return_value = new_server
        self.assertIs(service._get_server('New'), new_server)
        direct.assert_not_called()
        self.assertEqual(service._active_server['serverUrl'], 'http://old.test')
        service._get_server = Mock(return_value=None)
        self.assertEqual(service.fetch_libraries('New'), (None, None, 'Server not found'))

    def test_library_discovery_failure_is_not_reported_as_a_successful_connection(self):
        app = Flask(__name__)
        app.register_blueprint(jellyfin_bp, url_prefix='/api/jellyfin')
        app.register_blueprint(emby_bp, url_prefix='/api/emby')
        for source in ('jellyfin', 'emby'):
            with self.subTest(source=source):
                service = Mock()
                service.preview_connection.return_value = ('Server', None, 'HTTP 403')
                setattr(app, f'{source}_service', service)
                response = app.test_client().post(f'/api/{source}/connect', json={'serverUrl': 'http://test', 'apiKey': 'key'})
                self.assertEqual(response.status_code, 502)
                self.assertFalse(response.json['connected'])

    @patch('app.blueprints.libraries._poster_session')
    def test_poster_uses_the_credentials_from_its_destination_snapshot(self, session):
        app = Flask(__name__)
        app.register_blueprint(libraries_bp, url_prefix='/api/libraries')
        get = session.return_value.get
        get.return_value = Mock(status_code=200, headers={'Content-Type': 'image/jpeg'},
                                iter_content=Mock(return_value=[b'\xff\xd8\xfffixture-poster']))
        for source, cls in (('jellyfin', JellyfinService), ('emby', EmbyService)):
            with self.subTest(source=source):
                service = cls()
                setattr(app, f'{source}_service', service)
                service.save_active_server('http://original.test', 'original-fixture-key', 'Original')
                build_headers = service.connection_headers
                expected = build_headers('original-fixture-key')

                def change_connection(api_key):
                    service.save_active_server('http://other.test', 'other-fixture-key', 'Other')
                    return build_headers(api_key)

                with patch.object(service, 'connection_headers', side_effect=change_connection):
                    response = app.test_client().get(f'/api/libraries/image-proxy?source={source}&itemId=poster')
                self.assertEqual(response.status_code, 200)
                self.assertTrue(get.call_args.args[0].startswith('http://original.test/'))
                self.assertEqual(get.call_args.kwargs['headers'], expected)

    @patch('requests.get')
    def test_paginated_inventory_keeps_the_same_destination_and_credentials(self, get):
        for cls in (JellyfinService, EmbyService):
            with self.subTest(server=cls.__name__):
                service = cls()
                service.save_active_server('http://original.test', 'original-fixture-key', 'Original')
                service._libraries_cache = [{'id': 'movies', 'title': 'Movies'}]
                get.reset_mock()

                def load_page(url, *, headers, params, **kwargs):
                    if params['StartIndex'] == '0':
                        service.save_active_server('http://other.test', 'other-fixture-key', 'Other')
                    return Mock(status_code=200, json=Mock(return_value={
                        'Items': [{'Name': 'Movie'}], 'TotalRecordCount': 2,
                    }))

                get.side_effect = load_page
                movies, error = service.get_movies('Movies')
                self.assertIsNone(movies)
                self.assertEqual(error, 'Media connection changed.')
                self.assertEqual(get.call_count, 2)
                for call in get.call_args_list:
                    self.assertEqual(call.args[0], 'http://original.test/Items')
                    self.assertEqual(call.kwargs['headers'], service.connection_headers('original-fixture-key'))
                    self.assertFalse(call.kwargs['allow_redirects'])


class PosterCacheTests(unittest.TestCase):
    @patch('app.blueprints.libraries._poster_session')
    @patch('app.services.config_store.get', return_value={'imageCacheEnabled': True})
    def test_artwork_cache_is_scoped_to_server_and_credentials(self, config_get, session):
        get = session.return_value.get
        _image_cache.clear()
        self.addCleanup(_image_cache.clear)
        app = Flask(__name__)
        app.register_blueprint(libraries_bp, url_prefix='/api/libraries')
        service = JellyfinService()
        app.jellyfin_service = service
        service._server_url = 'http://first.test'
        service._api_key = 'first-key'
        client = app.test_client()
        first, second, third = (Mock(status_code=200, headers={'Content-Type': 'image/jpeg'},
                                     iter_content=Mock(return_value=[b'\xff\xd8\xff' + content]))
                                for content in (b'first', b'second', b'third'))
        get.side_effect = [first, second, third]
        url = '/api/libraries/image-proxy?source=jellyfin&itemId=same-id'
        self.assertEqual(client.get(url).data, b'\xff\xd8\xfffirst')
        self.assertEqual(client.get(url).data, b'\xff\xd8\xfffirst')
        self.assertEqual(get.call_count, 1)
        service._server_url = 'http://second.test'
        self.assertEqual(client.get(url).data, b'\xff\xd8\xffsecond')
        service._api_key = 'new-key'
        response = client.get(url)
        self.assertEqual(response.data, b'\xff\xd8\xffthird')
        self.assertIn('no-cache', response.headers['Cache-Control'])
        for upstream in (first, second, third):
            upstream.close.assert_called_once()
        service._server_url = None
        self.assertEqual(client.get(url).status_code, 404)


if __name__ == '__main__':
    unittest.main()
