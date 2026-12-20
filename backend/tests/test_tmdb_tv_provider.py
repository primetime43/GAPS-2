import unittest
from unittest.mock import Mock, patch

from flask import Flask

from app.blueprints.tvdb import tvdb_bp
from app.blueprints.sonarr import sonarr_bp
from app.services.tmdb_service import TmdbService


class _MediaService:
    def get_active_server(self):
        return self.active_server

    def __init__(self):
        self.active_server = {'server': 'Test server', 'token': 'test-token'}
        self.shows_cache = {}

    def get_show_inventory(self, name, *, refresh):
        self.get_shows(name)
        return self.shows_cache[name], None

    def get_shows(self, name):
        self.shows_cache[name] = {
            'shows': [{'name': 'Owned', 'year': 2020, 'tmdbId': 10, 'tvdbId': None}],
            'tmdbIds': [10],
            'tvdbIds': [],
        }
        return self.shows_cache[name]['shows'], None


class TmdbTvProviderRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config['TESTING'] = True
        self.app.register_blueprint(tvdb_bp, url_prefix='/api/tvdb')
        self.app.register_blueprint(sonarr_bp, url_prefix='/api/sonarr')
        self.app.tvdb_service = Mock(is_configured=False, scan_progress={'status': 'idle'})
        self.app.tmdb_service = Mock(api_key='tmdb-key', tv_scan_progress={'status': 'idle'})
        self.app.sonarr_service = Mock()
        self.media = _MediaService()
        self.app.plex_service = self.media
        self.app.jellyfin_service = self.media
        self.app.emby_service = self.media
        self.client = self.app.test_client()
        self.config = patch(
            'app.blueprints.tvdb.config_store.get',
            side_effect=lambda key, default=None: (
                {'tvMetadataProvider': 'tmdb'} if key == 'preferences' else default
            ),
        )
        self.config.start()

    def tearDown(self):
        self.config.stop()

    def test_scan_uses_tmdb_ids_without_a_tvdb_key(self):
        response = self.client.post('/api/tvdb/scan', json={
            'libraryNames': ['TV', 'Archive'], 'source': 'plex', 'showExisting': True,
        })

        self.assertEqual(response.status_code, 200)
        self.app.tmdb_service.start_tv_scan.assert_called_once_with(
            owned_shows=[{'name': 'Owned', 'year': 2020, 'tmdbId': 10, 'tvdbId': None,
                          'libraries': ['TV', 'Archive']}],
            owned_tmdb_ids={10}, show_existing=True, library_names=['TV', 'Archive'],
        )
        self.app.tvdb_service.start_scan.assert_not_called()

    def test_single_show_lookup_uses_tmdb_recommendations_and_language_aware_service(self):
        self.app.tmdb_service.find_similar_shows.return_value = ([{
            'tmdbId': 20, 'name': 'Related', 'year': '2021',
            'posterUrl': None, 'overview': '', 'owned': False,
        }], None)

        response = self.client.get('/api/tvdb/show', query_string={
            'tmdbId': 10, 'libraryNames': 'TV', 'source': 'plex',
        })

        self.assertEqual(response.status_code, 200)
        self.app.tmdb_service.find_similar_shows.assert_called_once_with(
            'tmdb-key', 10, {10}, {'owned|2020'}, pages=3,
        )
        self.assertEqual(response.json['gaps'][0]['tmdbId'], 20)
        self.assertEqual(response.json['gaps'][0]['recommendationSource'], 'Owned')
        self.assertEqual(response.json['gaps'][0]['libraries'], ['TV'])
        self.assertEqual(response.json['gaps'][0]['franchiseName'], '')
        self.app.tmdb_service.get_tv_external_ids_batch.assert_not_called()

    def test_recommendation_scan_attributes_each_group_to_its_seed_libraries(self):
        service = TmdbService.__new__(TmdbService)
        service._api_key = 'test-key'
        service._tv_scan = Mock()
        service._collect_recommendations = Mock(side_effect=lambda *_args, **_kwargs: [{'tmdbId': 20}])

        result = service.find_tv_recommendation_gaps([
            {'tmdbId': 10, 'name': 'First seed', 'libraries': ['TV', 'Archive']},
            {'tmdbId': 11, 'name': 'Second seed', 'libraries': ['Anime']},
        ], {10, 11})

        self.assertEqual([(g['recommendationSource'], g['libraries']) for g in result.gaps], [
            ('First seed', ['TV', 'Archive']),
            ('Second seed', ['Anime']),
        ])

    def test_sonarr_resolves_tmdb_id_only_when_a_show_is_added(self):
        self.app.tmdb_service.get_tv_external_ids.return_value = {'tvdbId': 200}
        self.app.sonarr_service.add_series.return_value = (True, 'Added')

        response = self.client.post('/api/sonarr/add', json={'tmdb_id': 20, 'title': 'Related'})

        self.assertEqual(response.status_code, 200)
        self.app.tmdb_service.get_tv_external_ids.assert_called_once_with(20)
        self.app.sonarr_service.add_series.assert_called_once_with(
            200, title='Related', source='', server='', library_names=[], root_folder_path='',
        )

    def test_progress_and_cancel_use_explicit_provider(self):
        self.app.tmdb_service.tv_scan_progress = {'status': 'scanning', 'gaps': ['tmdb']}
        self.app.tvdb_service.scan_progress = {'status': 'scanning', 'gaps': ['tvdb']}
        self.app.tvdb_service.cancel_scan.return_value = True

        progress = self.client.get('/api/tvdb/scan/progress?provider=tvdb')
        cancelled = self.client.post('/api/tvdb/scan/cancel', json={'provider': 'tvdb'})

        self.assertEqual(progress.json['gaps'], ['tvdb'])
        self.assertTrue(cancelled.json['cancelled'])
        self.app.tvdb_service.cancel_scan.assert_called_once_with()
        self.app.tmdb_service.cancel_tv_scan.assert_not_called()


if __name__ == '__main__':
    unittest.main()
