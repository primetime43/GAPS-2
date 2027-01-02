import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from flask import Flask

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.blueprints.tv_completeness import tv_completeness_bp
from app.services import config_store, episode_store, movie_store
from app.services.media_servers import load_item_episodes
from app.services.notification_service import NotificationService
from app.services.plex_service import PlexService
from app.services.schedule_service import HISTORY_KEY, ScheduleService
from app.services.tv_completeness import CompletenessError, RESULTS_KEY, TvCompletenessService, server_scope
from app.services.tmdb_service import TmdbEpisodeMetadataError, TmdbService


class EpisodeStorageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder, _cache={}, _fernet=None,
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _KEY_FILE=str(self.root / '.config.key')))
        self.tmdb = Mock(api_key='fixture')
        self.tmdb.get_tv_scan_metadata.return_value = dict(name='Title', posterUrl=None, seasons=[1])
        self.tmdb.get_tv_season_episodes.return_value = [
            dict(episode_number=i, air_date='2020-01-01') for i in (1, 2)]
        self.service = TvCompletenessService(self.tmdb)

    def media(self, name):
        active = dict(server=name, serverUrl='http://lab.invalid/' + name)
        media = Mock(_api_key='fixture')
        media.get_active_server.return_value = active
        media.get_show_inventory.return_value = (dict(shows=[dict(serverId='1', name=name, tmdbId=42)]), None)
        media.get_library_episodes.return_value = ({}, None)
        return media, active, server_scope('jellyfin', active, media)

    def test_bulk_seeds_keep_first_edition_order_and_all_ranges(self):
        with closing(movie_store.workspace()) as db:
            catalog = episode_store.Catalog(db)
            shows = [dict(serverId=str(i), tmdbId=600-i, name=str(i)) for i in range(501)]
            shows.extend([dict(serverId='extra', tmdbId=600, name='later'),
                          dict(serverId='bad', tmdbId=700, name='invalid')])
            catalog.items(dict(Id=str(i), SeriesId=str(i), ParentIndexNumber=1, IndexNumber=1)
                          for i in range(501))
            catalog.items([dict(Id='other', SeriesId='extra', ParentIndexNumber=1, IndexNumber=5),
                           dict(Id='bad', SeriesId='bad')])
            catalog.library('Z', shows, None)
            catalog.library('A', shows[:1], None)
            self.assertEqual(list(catalog.ids()), list(range(600, 99, -1)))
            editions, ownership = catalog.page([600, 100])
            self.assertEqual(editions[600], [('Z', '0', None), ('A', '0', None)])
            self.assertIn((1, 1), ownership[600, 'Z'])
            self.assertIn((1, 5), ownership[600, 'Z'])
            self.assertNotIn((600, 'A'), ownership)
            self.assertIn((1, 1), ownership[100, 'Z'])
            self.assertEqual(db.execute('SELECT id FROM unchecked').fetchall(), [('700',)])

    def test_sorted_results_reopen_without_temporary_keys_and_keep_ties(self):
        key = RESULTS_KEY + '_' + 'a' * 64
        data = [dict(name=('z', 'ß', 'SS')[i % 3], library=('Z', 'A')[i % 2],
                     tmdbId=i, overview='x' * (530000 if i == 130 else 1)) for i in range(259)]
        expected = sorted(data, key=lambda row: (row['name'].casefold(), row['library']))
        with closing(movie_store.workspace()) as db:
            catalog = episode_store.Catalog(db)
            for row in data:
                catalog.add(row)
            ordered = catalog.ordered()
            self.assertEqual(list(ordered), expected)
            self.assertEqual(catalog.pending, [])
            self.assertFalse(ordered.db.execute('SELECT 1 FROM sqlite_temp_master').fetchone())
            config_store.put(key, dict(shows=ordered))
        reopened = config_store.get(key)['shows']
        self.assertIsNotNone(reopened.path)
        self.assertEqual(list(reopened), expected)

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (OSError)')
    def test_partial_output_batch_is_not_published_on_failure(self):
        media, active, scope = self.media('A')
        self.assertIsNone(self.service.run_scheduled('jellyfin', media, active, ['TV'])[1])
        before = self.service.status(scope)['result']
        with patch.object(episode_store.Catalog, 'flush', side_effect=OSError('full')):
            _, error = self.service.run_scheduled('jellyfin', media, active, ['New'])
        self.assertIsNotNone(error)
        self.assertEqual(self.service.status(scope)['result'], before)

    def test_ranges_do_not_expand_and_invalid_editions_are_skipped(self):
        with closing(movie_store.workspace()) as db:
            catalog = episode_store.Catalog(db)
            catalog.items([
                dict(Id='a', SeriesId='1', ParentIndexNumber=0, IndexNumber=2, IndexNumberEnd=10**9),
                dict(Id='b', SeriesId='1', ParentIndexNumber=0, IndexNumber=1),
                dict(Id='c', SeriesId='1', IsVirtualItem=True),
                dict(Id='d', SeriesId='2', ParentIndexNumber=0, IndexNumber=0),
                dict(Id='e', SeriesId='2'),
            ])
            catalog.library('TV', [dict(serverId=s, tmdbId=42, name='X') for s in ('1', '2')], None)
            _, ownership = catalog.page([42])
            owned = ownership[42, 'TV']
            self.assertIn((0, 10**9), owned)
            self.assertIn((0, 1), owned)
            self.assertNotIn((0, 0), owned)
            self.assertEqual(db.execute('SELECT count(*) FROM unchecked').fetchone()[0], 1)

    def test_concurrent_scopes_keep_readers_and_reject_duplicate_scan(self):
        first, second = self.media('A'), self.media('B')
        rendezvous = threading.Barrier(3, timeout=10)
        release = threading.Event()

        def wait_for_both(key):
            rendezvous.wait()
            self.assertTrue(release.wait(10))
            return dict(name='Title', posterUrl=None, seasons=[1])

        self.tmdb.get_tv_scan_metadata.side_effect = wait_for_both
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(self.service.run_scheduled, 'jellyfin', media, active, [active['server']])
                    for media, active, _ in (first, second)]
            try:
                rendezvous.wait()
                for media, active, scope in (first, second):
                    self.assertTrue(self.service.status(scope)['scanning'])
                    self.assertIsNone(self.service.manual_progress(scope))
                    with self.assertRaises(CompletenessError):
                        self.service.start('jellyfin', media, active, ['TV'])
            finally:
                release.set()
            for job in jobs:
                self.assertIsNone(job.result()[1])
        for name, (_, _, scope) in zip(('A', 'B'), (first, second)):
            self.assertEqual(self.service.status(scope)['result']['shows'][0]['library'], name)

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (OSError)')
    def test_legacy_and_active_reader_survive_failure_and_replacement(self):
        media, active, scope = self.media('A')
        config_store.put(RESULTS_KEY, {scope: dict(shows=[], checkedCount=9)})
        path = self.root / (RESULTS_KEY + '.json')
        previous = path.read_bytes()
        self.assertEqual(self.service.status(scope)['result']['checkedCount'], 9)

        def scan(name):
            return self.service.run_scheduled('jellyfin', media, active, [name])

        with patch.object(config_store.Catalog, 'write', side_effect=OSError('full')):
            self.assertIsNotNone(scan('fail')[1])
        self.assertEqual(path.read_bytes(), previous)
        self.assertIsNone(scan('first')[1])
        reopened = TvCompletenessService(self.tmdb)
        reader = reopened.status(scope)['result']['shows']
        with patch.object(config_store.Catalog, 'write', side_effect=OSError('full')):
            self.assertIsNotNone(scan('fail')[1])
        self.assertEqual(reopened.status(scope)['result']['libraries'], ['first'])
        self.assertIsNone(scan('second')[1])
        self.assertEqual(reader[0]['library'], 'first')
        self.assertEqual(reopened.status(scope)['result']['libraries'], ['second'])
        self.assertFalse(path.exists())

    def test_stop_during_inventory_preserves_saved_sqlite_and_only_targets_the_observed_run(self):
        media, active, scope = self.media('A')
        self.assertIsNone(self.service.run_scheduled('jellyfin', media, active, ['previous'])[1])
        app = Flask(__name__)
        app.jellyfin_service = media
        app.tv_completeness_service = self.service
        app.register_blueprint(tv_completeness_bp, url_prefix='/episodes')
        client = app.test_client()
        cancel = '/episodes/scan/cancel?source=jellyfin'
        self.assertEqual(client.post(cancel, json={}).status_code, 400)
        self.assertEqual(client.post(cancel, json={'runId': 'stale'}).status_code, 409)
        started, release = threading.Event(), threading.Event()

        workers = []

        def page(library, *, sink):
            workers.append(threading.current_thread())
            started.set()
            self.assertTrue(release.wait(10))
            sink.items([])
            self.fail('unexpected next page')

        media.get_library_episodes.side_effect = page
        with patch('app.services.tv_completeness.orphans.publish') as publish:
            self.assertEqual(client.post('/episodes/scan?source=jellyfin', json={'libraries': ['A']}).status_code, 202)
            try:
                self.assertTrue(started.wait(10))
                progress = client.get('/episodes?source=jellyfin&paged=true&monitor=true').json
                self.assertEqual(progress['activeLibraries'], ['A'])
                self.assertEqual(client.get('/episodes?source=jellyfin&summary=true').json, {'scanning': True})
                token = progress['runId']
                self.assertEqual(client.post(cancel, json={'runId': 'old'}).status_code, 409)
                self.assertFalse(self.service.cancel('other', token))
                self.assertEqual(client.post(cancel, json={'runId': token}).status_code, 202)
                self.assertTrue(self.service.manual_progress(scope)['cancelling'])
            finally:
                release.set()
                for worker in workers:
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
            publish.assert_not_called()
        status = self.service.status(scope)
        self.assertFalse(status['scanning'])
        self.assertIsNone(status['error'])
        self.assertEqual(status['cancelledRunId'], token)
        self.assertEqual(status['result']['libraries'], ['previous'])
        self.assertEqual(client.get('/episodes?source=jellyfin&summary=true').json,
                         dict(scanning=False, completedAt=status['result']['completedAt']))
        self.assertEqual(client.post(cancel, json={'runId': token}).status_code, 409)
        media.get_library_episodes.side_effect = None
        self.assertIsNone(self.service.run_scheduled('jellyfin', media, active, ['new'])[1])
        self.assertNotIn('cancelledRunId', self.service.status(scope))

    def test_cancel_scheduled_between_seasons_skips_email_and_publication(self):
        media, active, scope = self.media('B')
        self.tmdb.get_tv_scan_metadata.return_value['seasons'] = [1, 2, 3]

        def season(key, number):
            self.assertTrue(self.service.cancel(scope, self.service.status(scope)['runId']))
            return []

        self.tmdb.get_tv_season_episodes.side_effect = season
        app = Flask(__name__)
        app.jellyfin_service = media
        app.tv_completeness_service = self.service
        app.notification_service = Mock()
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = app
        with patch.object(scheduler, '_record_last_run') as record:
            scheduler._run_episode_scan(['TV'], 'jellyfin')
        self.tmdb.get_tv_season_episodes.assert_called_once_with(42, 1)
        self.assertEqual(record.call_args.kwargs['status'], 'skipped')
        app.notification_service.email_tv_completeness.assert_not_called()
        self.assertIsNone(self.service.status(scope)['result'])

    def test_late_cancel_cannot_publish_or_clear_exclusions(self):
        media, active, scope = self.media('C')
        with patch('app.services.tv_completeness.threading.Thread') as thread:
            self.service.start('jellyfin', media, active, ['TV'])
        job = thread.call_args.kwargs
        token = self.service.manual_progress(scope)['runId']

        def switch():
            self.assertTrue(self.service.cancel(scope, token))
            return active

        media.get_active_server.side_effect = switch
        with patch.object(self.service, '_scan', return_value={'_absent': {'42'}}), \
                patch.object(config_store, 'put') as put, patch('app.services.tv_completeness.orphans.publish') as publish:
            job['target'](*job['args'])
            publish.assert_not_called()
            put.assert_not_called()
        self.assertEqual(self.service.status(scope)['cancelledRunId'], token)

    def test_streamed_exclusions_are_reversible_after_restart(self):
        media, active, scope = self.media('A')
        self.assertIsNone(self.service.run_scheduled('jellyfin', media, active, ['TV'])[1])
        app = Flask(__name__)
        app.jellyfin_service = media
        app.tv_completeness_service = self.service
        app.register_blueprint(tv_completeness_bp, url_prefix='/api/tv-completeness')
        client = app.test_client()
        url = '/api/tv-completeness/exclusions?source=jellyfin'
        with client.put(url, json=dict(tmdbId=42, exclude=True)) as response:
            self.assertTrue(response.is_streamed)
            self.assertEqual(response.json['result']['shows'], [])
        app.tv_completeness_service = TvCompletenessService(self.tmdb)
        self.assertEqual(app.tv_completeness_service.status(scope)['result']['incompleteCount'], 0)
        with client.put(url, json=dict(tmdbId=42, exclude=False)) as response:
            self.assertEqual(response.json['result']['shows'][0]['missingEpisodeCount'], 2)


class TvCompletenessTests(unittest.TestCase):
    def setUp(self):
        self.active = {'server': 'Test', 'server_url': 'http://media.example'}
        self.media = Mock()
        self.media.get_active_server.return_value = self.active
        self.media.get_show_inventory.side_effect = self.inventory
        self.media.get_library_episodes.side_effect = self.episodes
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
        # The scoped episode rule view shares the configuration cache directly.
        # Isolate it as well as the mocked history and result sidecars below.
        self.enterContext(patch.multiple(config_store, _cache={}, _episode_views={},
                                         _encrypt_and_write=Mock()))
        for method, effect in [('get', self.saved.get), ('put', self.saved.__setitem__)]:
            patcher = patch(f'app.services.tv_completeness.config_store.{method}', side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def inventory(self, library, *, refresh, cache_result):
        self.assertTrue(refresh)
        self.assertFalse(cache_result)
        rows, error = self.media.get_shows(library, fresh=refresh)
        return {'shows': rows}, error

    def episodes(self, library, *, sink):
        data, error = self.media.episode_rows(library)
        for series, owned in data.items():
            if owned is None:
                sink.items([dict(SeriesId=series)])
            else:
                sink.items(dict(SeriesId=series, ParentIndexNumber=s, IndexNumber=e) for s, e in owned)
        return {}, error

    def scan(self):
        self.media.get_shows.side_effect = [
            ([{'name': 'Series', 'tmdbId': 42, 'serverId': 'one'},
              {'name': 'Unmatched', 'serverId': 'unknown'}], None),
            ([{'name': 'Series', 'imdbId': 'tt123', 'serverId': 'two'}], None),
        ]
        self.media.episode_rows.side_effect = [
            ({'one': {(1, 1)}}, None), ({'two': {(1, 2), (2, 1)}}, None),
        ]
        return self.service.run_scheduled('jellyfin', self.media, self.active, ['TV', 'Archive'])

    @staticmethod
    def response(status=200, data=None, headers=None):
        return Mock(status_code=status, headers=headers or {}, **{'json.return_value': data})

    def make_tmdb(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch('app.services.config_store.data_dir', return_value=folder.name):
            tmdb = TmdbService('https://tmdb.invalid', 'https://images.invalid')
        self.addCleanup(tmdb._movie_db.db.close)
        tmdb._api_key = 'test-key'
        tmdb._session.close()
        tmdb._session = Mock()
        return tmdb

    def prepare_episode_scan(self, fetch):
        tmdb = self.make_tmdb()
        tmdb._session.get.side_effect = fetch
        self.service = TvCompletenessService(tmdb)
        self.media.get_shows.side_effect = lambda library, **_: ([
            {'name': f'Show {number}', 'tmdbId': number, 'serverId': str(number)}
            for number in ({'TV': [1, 2, 3], 'Archive': [2]}[library])
        ], None)
        self.media.episode_rows.return_value = ({}, None)
        return tmdb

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

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (CompletenessError)')
    def test_failed_rescan_keeps_last_results(self):
        result, _ = self.scan()
        self.media.get_shows.side_effect = None
        self.media.get_shows.return_value = (None, 'Connection failed')
        _, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
        self.assertIn('Could not load shows', error)
        self.assertEqual(self.service.status(self.scope)['result'], result)

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (OSError)')
    def test_manual_progress_never_loads_a_result_and_is_cleared_on_failure(self):
        with patch('app.services.tv_completeness.threading.Thread') as worker:
            self.service.start('jellyfin', self.media, self.active, ['TV'])
        with patch('app.services.tv_completeness._saved', side_effect=AssertionError('unexpected saved scan read')):
            progress = self.service.manual_progress(self.scope)
            self.assertTrue(progress['manual'])
            self.assertTrue(progress['scanning'])
            self.assertIsNone(progress['result'])
            self.assertIsNone(self.service.manual_progress('different server'))
        job = worker.call_args.kwargs
        with patch.object(self.service, '_scan', side_effect=OSError('interrupted')):
            job['target'](*job['args'])
        self.assertIsNone(self.service.manual_progress(self.scope))
        self.assertFalse(self.service.status(self.scope)['scanning'])

    def test_manual_season_failure_skips_only_that_show_and_rechecks_it_next_scan(self):
        failure = self.response(404)

        def fetch(url, **_):
            if url.endswith('/tv/2/season/1') and failure is not None:
                return failure
            if '/season/' in url:
                return self.response(data={'episodes': [{'episode_number': 1, 'air_date': '2020-01-01'}]})
            return self.response(data={'seasons': [{'season_number': 1}]})

        self.prepare_episode_scan(fetch)
        libraries = ['TV', 'Archive']
        with patch('app.services.tv_completeness.threading.Thread') as worker:
            self.service.start('jellyfin', self.media, self.active, libraries)
        job = worker.call_args.kwargs
        job['target'](*job['args'])
        status = self.service.status(self.scope)
        self.assertIsNone(status['error'])
        result = status['result']
        self.assertEqual(result['checkedCount'], 2)
        self.assertEqual(result['uncheckedCount'], 1)
        self.assertEqual([show['tmdbId'] for show in result['shows']], [1, 3])
        self.assertEqual(result['uncheckedDetails'], ['Show 2 (TMDB 2) · TV, Archive · Season 1 · HTTP 404'])

        failure = None
        result, error = self.service.run_scheduled('jellyfin', self.media, self.active, libraries)
        self.assertIsNone(error)
        self.assertEqual(result['checkedCount'], 3)
        self.assertEqual(result['uncheckedCount'], 0)
        self.assertEqual([show['library'] for show in result['shows'] if show['tmdbId'] == 2], ['Archive', 'TV'])

    def test_scheduled_scan_retries_transient_failures_and_preserves_good_results(self):
        def fetch(url, **_):
            if url.endswith('/tv/1'):
                raise requests.Timeout('https://tmdb.invalid/tv/1?api_key=test-key')
            if url.endswith('/tv/2/season/1'):
                return self.response(503)
            if '/season/' in url:
                return self.response(data={'episodes': [{'episode_number': 1, 'air_date': '2020-01-01'}]})
            return self.response(data={'seasons': [{'season_number': 1}]})

        tmdb = self.prepare_episode_scan(fetch)
        app = Flask(__name__)
        app.jellyfin_service = self.media
        app.tv_completeness_service = self.service
        app.notification_service = Mock()
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = app
        with patch('app.services.tmdb_service.time.sleep'):
            scheduler._run_episode_scan(['TV', 'Archive'], 'jellyfin')

        result = self.service.status(self.scope)['result']
        self.assertEqual([show['tmdbId'] for show in result['shows']], [3])
        self.assertEqual(result['uncheckedCount'], 2)
        self.assertEqual(result['uncheckedDetails'], [
            'Show 1 (TMDB 1) · TV · TMDB request timed out',
            'Show 2 (TMDB 2) · TV, Archive · Season 1 · HTTP 503',
        ])
        requests_made = [call.args[0] for call in tmdb._session.get.call_args_list]
        self.assertEqual(requests_made.count('https://tmdb.invalid/tv/1'), 2)
        self.assertEqual(requests_made.count('https://tmdb.invalid/tv/2/season/1'), 2)
        entry = self.saved[HISTORY_KEY][0]
        self.assertEqual((entry['status'], entry['checkedCount'], entry['uncheckedCount'], entry['missing']), ('partial', 1, 2, 1))
        self.assertEqual(entry['libraries'], ['TV', 'Archive'])
        self.assertEqual(entry['message'], '2 shows could not be checked.')
        app.notification_service.email_tv_completeness.assert_called_once_with(1, 2, 'TV, Archive')

    def test_missing_show_and_invalid_season_are_both_counted_as_unchecked(self):
        def fetch(url, **_):
            if url.endswith('/tv/1'):
                return self.response(404)
            if url.endswith('/tv/2/season/1'):
                return self.response(data={'episodes': None})
            if '/season/' in url:
                return self.response(data={'episodes': []})
            return self.response(data={'seasons': [{'season_number': 1}]})

        self.prepare_episode_scan(fetch)
        result, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
        self.assertIsNone(error)
        self.assertEqual(result['checkedCount'], 1)
        self.assertEqual(result['uncheckedCount'], 2)
        self.assertEqual(result['shows'], [])
        self.assertIn('Show 1 (TMDB 1) · TV · HTTP 404', result['uncheckedDetails'])
        self.assertIn('Show 2 (TMDB 2) · TV · Season 1 · Invalid TMDB episode list', result['uncheckedDetails'])

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (CompletenessError)')
    def test_global_provider_failure_keeps_last_successful_results(self):
        tmdb = self.prepare_episode_scan(lambda *_, **__: self.response(data={'seasons': []}))
        libraries = ['TV', 'Archive']
        prior, error = self.service.run_scheduled('jellyfin', self.media, self.active, libraries)
        self.assertIsNone(error)
        for status, detail in ((503, 'could not verify any shows'), (401, 'HTTP 401')):
            with self.subTest(status=status), patch('app.services.tmdb_service.time.sleep'):
                tmdb._session.get.side_effect = None
                tmdb._session.get.return_value = self.response(status)
                result, error = self.service.run_scheduled('jellyfin', self.media, self.active, libraries)
                self.assertIsNone(result)
                self.assertIn(detail, error)
                self.assertEqual(self.service.status(self.scope)['result'], prior)

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (CompletenessError)')
    def test_all_show_or_season_404s_preserve_results_in_manual_and_scheduled_scans(self):
        failed_lookup = None

        def fetch(url, **_):
            lookup = 'season' if '/season/' in url else 'show'
            if lookup == failed_lookup:
                return self.response(404)
            if lookup == 'season':
                return self.response(data={'episodes': [{'episode_number': 1, 'air_date': '2020-01-01'}]})
            return self.response(data={'seasons': [{'season_number': 1}]})

        self.prepare_episode_scan(fetch)
        libraries = ['TV', 'Archive']
        prior, error = self.service.run_scheduled('jellyfin', self.media, self.active, libraries)
        self.assertIsNone(error)
        self.assertEqual(prior['incompleteCount'], 3)

        app = Flask(__name__)
        app.jellyfin_service = self.media
        app.tv_completeness_service = self.service
        app.notification_service = Mock()
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = app

        for failed_lookup, detail in (
            ('show', 'Show 2 (TMDB 2) · TV, Archive · HTTP 404'),
            ('season', 'Show 2 (TMDB 2) · TV, Archive · Season 1 · HTTP 404'),
        ):
            with self.subTest(lookup=failed_lookup):
                with patch('app.services.tv_completeness.threading.Thread') as worker:
                    self.service.start('jellyfin', self.media, self.active, libraries)
                job = worker.call_args.kwargs
                job['target'](*job['args'])
                status = self.service.status(self.scope)
                self.assertEqual(status['result'], prior)
                self.assertIn('3 shows could not be checked', status['error'])
                self.assertIn(detail, status['error'])

                scheduler._run_episode_scan(libraries, 'jellyfin')
                entry = self.saved[HISTORY_KEY][0]
                self.assertEqual(entry['status'], 'error')
                self.assertEqual(entry['message'], status['error'])
                self.assertEqual(self.service.status(self.scope)['result'], prior)
                app.notification_service.email_tv_completeness.assert_not_called()

        other = {**self.active, 'server_url': 'http://other-media.example'}
        other_scope = server_scope('jellyfin', other, self.media)
        self.media.get_active_server.return_value = other
        scheduler._run_episode_scan(libraries, 'jellyfin')
        status = self.service.status(other_scope)
        self.assertIsNone(status['result'])
        self.assertIn('3 shows could not be checked', status['error'])
        self.assertEqual(self.service.status(self.scope)['result'], prior)
        app.notification_service.email_tv_completeness.assert_not_called()

        failed_lookup = None
        self.media.get_active_server.return_value = self.active
        scheduler._run_episode_scan(['Archive'], 'jellyfin')
        status = self.service.status(self.scope)
        self.assertIsNone(status['error'])
        self.assertEqual(status['result']['libraries'], ['Archive'])
        self.assertEqual(status['result']['incompleteCount'], 1)
        self.assertEqual(self.saved[HISTORY_KEY][0]['status'], 'success')
        self.assertIsNone(self.service.status(other_scope)['result'])
        app.notification_service.email_tv_completeness.assert_called_once_with(1, 0, 'Archive')

    def test_empty_or_complete_library_replaces_prior_gaps(self):
        def fetch(url, **_):
            if '/season/' in url:
                return self.response(data={'episodes': [{'episode_number': 1, 'air_date': '2020-01-01'}]})
            return self.response(data={'seasons': [{'season_number': 1}]})

        for empty in (False, True):
            with self.subTest(empty=empty):
                self.prepare_episode_scan(fetch)
                prior, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
                self.assertIsNone(error)
                self.assertEqual(prior['incompleteCount'], 3)
                if empty:
                    self.media.get_shows.side_effect = None
                    self.media.get_shows.return_value = ([], None)
                else:
                    self.media.episode_rows.return_value = ({str(n): {(1, 1)} for n in range(1, 4)}, None)
                result, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
                self.assertIsNone(error)
                self.assertEqual(result['checkedCount'], 0 if empty else 3)
                self.assertEqual(result['shows'], [])
                self.assertEqual(self.service.status(self.scope)['result'], result)

    def test_episode_metadata_respects_retry_after(self):
        tmdb = self.make_tmdb()
        episodes = [{'episode_number': 1}]
        tmdb._session.get.side_effect = [
            self.response(429, headers={'Retry-After': '0'}), self.response(data={'episodes': episodes}),
            self.response(429, headers={'Retry-After': '120'}),
        ]
        self.assertEqual(tmdb.get_tv_season_episodes(42, 1), episodes)
        for season in (2, 3):
            with self.assertRaisesRegex(TmdbEpisodeMetadataError, 'HTTP 429'):
                tmdb.get_tv_season_episodes(42, season)
        self.assertEqual(tmdb._session.get.call_count, 3)

    @expected_logs('app.services.tv_completeness', 'TV completeness scan failed (CompletenessError)')
    def test_unnumbered_server_episodes_do_not_create_false_gaps(self):
        self.media.get_shows.return_value = ([{'name': 'Series', 'tmdbId': 42, 'serverId': 'one'}], None)
        self.media.episode_rows.return_value = ({'one': None}, None)
        result, error = self.service.run_scheduled('jellyfin', self.media, self.active, ['TV'])
        self.assertIsNone(result)
        self.assertIn('1 show could not be checked', error)
        self.assertIsNone(self.service.status(self.scope)['result'])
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
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['status'], 'partial')
        self.assertEqual(scheduler._record_last_run.call_args.kwargs['media_type'], 'episodes')
        self.assertEqual(notify.call_args.args[0], 'email')
        self.assertIn('Incomplete TV shows: 1', notify.call_args.args[2])
        self.assertIn('Shows that could not be checked: 1', notify.call_args.args[2])

    def test_scheduled_zero_missing_counts_distinguish_partial_complete_and_empty_libraries(self):
        def fetch(url, **_):
            if failure_status and url.endswith('/tv/1'):
                # This test checks the recorded status. A mocked sleep with a
                # real retry deadline would accumulate calls in a tight loop.
                return self.response(failure_status, headers={'Retry-After': '0'})
            return self.response(data={'seasons': []})

        self.prepare_episode_scan(fetch)
        app = Flask(__name__)
        app.jellyfin_service = self.media
        app.tv_completeness_service = self.service
        app.notification_service = Mock()
        scheduler = ScheduleService.__new__(ScheduleService)
        scheduler._app = app

        for failure_status, expected in (
            (404, ('partial', 2, 1, 0)),
            (429, ('partial', 2, 1, 0)),
            (None, ('success', 3, 0, 0)),
            (None, ('success', 0, 0, 0)),
        ):
            with self.subTest(failure_status=failure_status, expected=expected), patch('app.services.tmdb_service.time.sleep'):
                if expected[1] == 0:
                    self.media.get_shows.side_effect = None
                    self.media.get_shows.return_value = ([], None)
                scheduler._run_episode_scan(['TV'], 'jellyfin')
                entry = self.saved[HISTORY_KEY][0]
                self.assertEqual(tuple(entry[key] for key in ('status', 'checkedCount', 'uncheckedCount', 'missing')), expected)
                self.assertEqual(self.service.status(self.scope)['result']['shows'], [])

    def test_tmdb_episode_metadata_uses_preferred_language_and_original_fallback(self):
        tmdb = self.make_tmdb()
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
