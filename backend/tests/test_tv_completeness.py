import unittest
from datetime import date, timedelta
from unittest.mock import Mock, patch

from flask import Flask

from app.blueprints.tv_completeness import tv_completeness_bp
from app.services.media_servers import load_item_episodes
from app.services.notification_service import NotificationService
from app.services.plex_service import PlexService
from app.services.schedule_service import ScheduleService
from app.services.tv_completeness import TvCompletenessService, server_scope
from app.services.tmdb_service import TmdbService


class TvCompletenessTests(unittest.TestCase):
    def setUp(self):
        self.active = {'server': 'Test', 'server_url': 'http://media.example'}
        self.media = Mock()
        self.media.get_active_server.return_value = self.active
        self.tmdb = Mock(api_key='configured')
        self.tmdb.get_tv_scan_metadata.return_value = {
            'name': 'Série localisée',
            'seasons': [1, 2], 'posterUrl': 'https://image.tmdb.org/t/p/w500/poster.jpg',
        }
        self.tmdb.resolve_tv_tmdb_id.return_value = (42, None)
        self.tmdb.get_tv_season_episodes.side_effect = [
            [{'episode_number': n, 'air_date': air_date} for n, air_date in (
                (1, '2020-01-01'), (2, '2020-01-01'), (3, None),
                (4, (date.today() + timedelta(days=1)).isoformat()),
            )],
            [{'episode_number': 1, 'air_date': date.today().isoformat()}],
        ]
        self.service = TvCompletenessService(self.tmdb)
        self.scope = server_scope('jellyfin', self.active)
        self.saved = {}
        for method, effect in [('get', self.saved.get), ('put', self.saved.__setitem__)]:
            patcher = patch(f'app.services.tv_completeness.config_store.{method}', side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def scan(self):
        self.media.get_shows.side_effect = [
            ([{'name': 'Series', 'tmdbId': 42, 'serverId': 'one'},
              {'name': 'Unmatched', 'serverId': 'unknown'}], None),
            ([{'name': 'Series', 'imdbId': 'tt123', 'serverId': 'two'}], None),
        ]
        self.media.get_library_episodes.side_effect = [
            ({'one': {(1, 1)}}, None), ({'two': {(1, 2), (2, 1)}}, None),
        ]
        return self.service.run_scheduled('jellyfin', self.media, self.active, ['TV', 'Archive'])

    def test_dated_episodes_library_inventory_and_unique_count(self):
        result, error = self.scan()
        self.assertIsNone(error)
        self.assertEqual(result['incompleteCount'], 1)
        self.assertTrue(result['includesOwnedEpisodes'])
        self.assertEqual(result['checkedCount'], 1)
        self.assertEqual(result['uncheckedCount'], 1)
        self.assertEqual(self.service.status(self.scope)['progress'], {
            'processed': 1, 'total': 1, 'currentShow': 'Series',
        })
        archive, tv = result['shows']
        self.assertEqual(archive['name'], 'Série localisée')
        self.assertEqual(tv['name'], 'Série localisée')
        self.assertEqual(archive['posterUrl'], 'https://image.tmdb.org/t/p/w500/poster.jpg')
        self.assertEqual(archive['library'], 'Archive')
        self.assertEqual([(ep['number'], ep['owned']) for ep in archive['seasons'][0]['episodes']],
                         [(1, False), (2, True)])
        self.assertEqual([(ep['number'], ep['owned']) for ep in tv['seasons'][0]['episodes']],
                         [(1, True), (2, False)])
        self.assertEqual(archive['seasons'][1]['missingCount'], 0)
        self.assertTrue(archive['seasons'][1]['episodes'][0]['owned'])
        self.assertEqual(archive['affectedSeasonCount'], 1)
        self.assertEqual(tv['affectedSeasonCount'], 2)
        self.assertEqual(tv['missingEpisodeCount'], 2)
        self.assertFalse(tv['seasons'][0]['wholeSeason'])
        self.assertTrue(tv['seasons'][1]['wholeSeason'])
        self.assertEqual(self.tmdb.get_tv_scan_metadata.call_count, 1)
        self.tmdb.resolve_tv_tmdb_id.assert_called_once_with(imdb_id='tt123')

    def test_exclusions_apply_to_saved_results_and_can_be_restored(self):
        self.scan()
        status = self.service.set_exclusion(self.scope, 42, 1, 2, True)
        tv = status['result']['shows'][1]
        [exclusion] = status['exclusions']
        self.assertEqual(exclusion['posterUrl'], 'https://image.tmdb.org/t/p/w500/poster.jpg')
        self.assertEqual(exclusion['library'], 'Archive, TV')
        self.assertEqual(exclusion['airDate'], '2020-01-01')
        self.assertEqual(tv['affectedSeasonCount'], 1)
        self.assertEqual([(ep['number'], ep['owned']) for ep in tv['seasons'][0]['episodes']], [(1, True)])
        self.assertTrue(status['result']['shows'][0]['seasons'][0]['episodes'][1]['owned'])
        status = self.service.set_exclusion(self.scope, 42, 2, None, True)
        self.assertEqual([show['library'] for show in status['result']['shows']], ['Archive'])
        status = self.service.set_exclusion(self.scope, 42, None, None, True)
        self.assertEqual(status['result']['incompleteCount'], 0)
        self.assertEqual(len(status['exclusions']), 3)
        status = self.service.set_exclusion(self.scope, 42, None, None, False)
        self.assertEqual(status['result']['incompleteCount'], 1)
        self.assertIsNone(self.service.status(server_scope('emby', self.active))['result'])

    def test_legacy_saved_results_keep_missing_counts_and_exclusions(self):
        self.saved['tv_completeness_results'] = {self.scope: {
            'shows': [{'tmdbId': 42, 'name': 'Series', 'seasons': [{
                'number': 1, 'episodes': [{'number': 3, 'name': 'Episode 3'}],
            }]}],
        }}
        result = self.service.status(self.scope)['result']
        self.assertEqual(result['shows'][0]['missingEpisodeCount'], 1)
        self.assertEqual(result['shows'][0]['affectedSeasonCount'], 1)
        self.assertFalse(result.get('includesOwnedEpisodes', False))
        status = self.service.set_exclusion(self.scope, 42, 1, 3, True)
        self.assertEqual(status['result']['incompleteCount'], 0)

    def test_failed_rescan_keeps_last_results(self):
        result, _ = self.scan()
        self.media.get_shows.side_effect = None
        self.media.get_shows.return_value = (None, 'Connection failed')
        _, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
        self.assertIn('Could not load shows', error)
        self.assertEqual(self.service.status(self.scope)['result'], result)

    def test_unnumbered_server_episodes_do_not_create_false_gaps(self):
        self.media.get_shows.return_value = ([{'name': 'Series', 'tmdbId': 42, 'serverId': 'one'}], None)
        self.media.get_library_episodes.return_value = ({'one': None}, None)
        result, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
        self.assertIsNone(error)
        self.assertEqual(result['uncheckedCount'], 1)
        self.assertEqual(result['incompleteCount'], 0)
        self.tmdb.get_tv_scan_metadata.assert_not_called()

    def test_api_returns_saved_result_and_validates_exclusions(self):
        self.scan()
        app = Flask(__name__)
        app.jellyfin_service = self.media
        app.tv_completeness_service = self.service
        app.register_blueprint(tv_completeness_bp, url_prefix='/api/tv-completeness')
        client = app.test_client()
        self.assertEqual(client.get('/api/tv-completeness?source=jellyfin').json['result']['incompleteCount'], 1)
        url = '/api/tv-completeness/exclusions?source=jellyfin'
        self.assertEqual(client.put(url, json={'tmdbId': 42, 'episode': 2, 'exclude': True}).status_code, 400)
        response = client.put(url, json={'tmdbId': 42, 'exclude': True})
        self.assertEqual(response.json['result']['incompleteCount'], 0)

    def test_emby_jellyfin_inventory_includes_ranges_and_excludes_virtual_items(self):
        self.media.fetch_libraries.return_value = ([{'title': 'TV', 'id': 'tv'}], None)
        self.media._fetch_all_items.return_value = ([
            {'SeriesId': 'one', 'ParentIndexNumber': 0, 'IndexNumber': 1, 'IndexNumberEnd': 3},
            {'SeriesId': 'one', 'ParentIndexNumber': 1, 'IndexNumber': 1, 'LocationType': 'Virtual'},
        ], None)
        inventory, error = load_item_episodes(self.media, 'TV', 'http://media.example/Items', 10)
        self.assertIsNone(error)
        self.assertEqual(inventory, {'one': {(0, 1), (0, 2), (0, 3)}})
        self.assertEqual(self.media._fetch_all_items.call_args.args[1]['ExcludeLocationTypes'], 'Virtual')

    def test_plex_reads_episodes_by_series_and_season_from_library_api(self):
        plex = PlexService.__new__(PlexService)
        plex._active_server = {'server': 'Test'}
        plex._get_server = Mock()
        library = plex._get_server.return_value.library.section.return_value
        library.search.return_value = [Mock(grandparentRatingKey=10, parentIndex=0, index=3)]
        inventory, error = plex.get_library_episodes('TV')
        self.assertIsNone(error)
        self.assertEqual(inventory, {'10': {(0, 3)}})
        library.search.assert_called_once_with(libtype='episode')

    def test_schedule_uses_completeness_count_for_history_and_email(self):
        self.scan()
        app = Flask(__name__)
        app.jellyfin_service = self.media
        app.tv_completeness_service = Mock()
        app.tv_completeness_service.run_scheduled.return_value = (self.service.status(self.scope)['result'], None)
        app.notification_service = NotificationService()
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = app
        scheduler._load_config = Mock(return_value={'episodes': {'libraries': ['TV', 'Archive'], 'source': 'jellyfin'}})
        scheduler._record_last_run = Mock()
        self.saved['notifications'] = {'email': {'enabled': True}}
        with patch.object(app.notification_service, 'notify', return_value=(True, 'Sent')) as notify:
            scheduler._run_episode_scan_job()
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['missing'], 1)
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['media_type'], 'episodes')
        self.assertEqual(notify.call_args.args[0], 'email')
        self.assertIn('Incomplete TV shows: 1', notify.call_args.args[2])
        self.assertIn('Shows that could not be checked: 1', notify.call_args.args[2])

    def test_tmdb_episode_metadata_uses_preferred_language_and_original_fallback(self):
        tmdb = TmdbService.__new__(TmdbService)
        tmdb._base_url = 'https://api.themoviedb.org/3'
        tmdb._api_key = 'key'
        tmdb._language = 'fr'
        localized = Mock(status_code=200)
        localized.raise_for_status = Mock()
        localized.json.return_value = {'episodes': [
            {'id': 1, 'name': 'Pilote', 'overview': ''},
        ]}
        original = Mock(status_code=200)
        original.raise_for_status = Mock()
        original.json.return_value = {'episodes': [
            {'id': 1, 'name': 'Pilot', 'overview': 'Original summary'},
        ]}
        tmdb._session = Mock()
        tmdb._session.get.side_effect = [localized, original]

        episodes = tmdb.get_tv_season_episodes(42, 1)

        self.assertEqual(episodes[0]['name'], 'Pilote')
        self.assertEqual(episodes[0]['overview'], 'Original summary')
        self.assertEqual(tmdb._session.get.call_args_list[0].kwargs['params']['language'], 'fr')
        self.assertNotIn('language', tmdb._session.get.call_args_list[1].kwargs['params'])
