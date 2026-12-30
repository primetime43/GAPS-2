import tempfile
from copy import deepcopy
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from flask import Flask

if __package__:
    from .expected_logs import expected_storage
else:
    from expected_logs import expected_storage

from app.models.media_connection import ItemServerConnection

from app.blueprints.audio_analysis import audio_analysis_bp
from app.services.audio_analysis import PROFILES_KEY, AudioAnalysisService, classify, classify_versions, language_code, result_key
from app.services.audio_inventory import AudioInventoryError, ItemAudioInventory, plex_items
from app.services.schedule_service import ScheduleService


ACTIVE = {'server': 'Test', 'serverUrl': 'http://example.test', 'libraries': [
    {'title': 'Movies', 'type': 'movie', 'id': 'films'}, {'title': 'TV', 'type': 'show', 'id': 'series'},
]}
CONFIG = {'name': 'French films', 'kind': 'movie', 'libraries': ['Movies'],
          'preferred': 'fre', 'required': ['eng'], 'minimum': 1, 'multilingual': True}


class AudioRulesTests(TestCase):
    def test_languages_on_separate_versions_do_not_satisfy_one_version(self):
        criteria = CONFIG | {'preferred': 'fr', 'required': ['en']}
        versions = [{'streams': ['eng'], 'height': 1080}, {'streams': ['fra'], 'height': 720}]
        result = classify_versions(versions, criteria)
        self.assertEqual(result['languages'], ['en', 'fr'])
        self.assertEqual(result['status'], 'issues')
        self.assertEqual([version['missing'] for version in result['versions']], [['fr'], ['en']])
        self.assertEqual(classify_versions(versions + [{'streams': ['eng', 'fra']}], criteria)['status'], 'compliant')
        self.assertEqual(classify_versions(versions + [{'streams': ['und']}], criteria)['status'], 'undetermined')

    def test_normalizes_aliases_and_counts_distinct_languages(self):
        for french in ('fre', 'fra', 'fr-CA', 'French', 'fr_CA'):
            self.assertEqual(language_code(french), 'fr')
        self.assertEqual(classify(['fre', 'fra', 'fr-CA'], CONFIG | {'preferred': 'fr', 'required': []}), {
            'languages': ['fr'], 'unknown': None, 'status': 'issues', 'missing': [],
            'missingPreferred': False, 'belowMinimum': True,
        })
        result = classify(['eng', 'fr'], CONFIG | {'preferred': 'fr', 'required': ['en']})
        self.assertEqual(result['status'], 'compliant')

    def test_does_not_treat_missing_or_unspecified_metadata_as_confirmed_failure(self):
        criteria = CONFIG | {'preferred': 'fr', 'required': ['en']}
        for streams, unknown in (([], 'unavailable'), (['und'], 'unspecified'), (['en', None], 'unspecified')):
            with self.subTest(streams=streams):
                result = classify(streams, criteria)
                self.assertEqual(result['status'], 'undetermined')
                self.assertEqual(result['unknown'], unknown)
                self.assertEqual(result['missing'], [])
                self.assertFalse(result['missingPreferred'])
        self.assertEqual(classify(['fr', 'en', 'und'], criteria)['status'], 'compliant')
        missing = classify(['en', 'de'], criteria)
        self.assertTrue(missing['missingPreferred'])
        self.assertEqual(missing['missing'], ['fr'])


class AudioInventoryTests(TestCase):
    def test_plex_reads_track_metadata_and_collections_from_owned_items(self):
        movie = SimpleNamespace(
            ratingKey=12, title='Movie', year=2020, thumb='/movie', collections=[SimpleNamespace(tag='Saga')],
            isPartialObject=lambda: False, media=[SimpleNamespace(height=1080, parts=[
                SimpleNamespace(audioStreams=lambda: [SimpleNamespace(languageCode='fre', language='French')]),
            ]), SimpleNamespace(height=720, parts=[
                SimpleNamespace(audioStreams=lambda: [SimpleNamespace(languageCode='eng', language='English')]),
            ])],
        )
        section = Mock()
        section._buildSearchKey.side_effect = lambda libtype: libtype
        section.findItems.side_effect = [[movie], [SimpleNamespace(ratingKey=10, title='Saga', thumb='/saga')]]
        query = Mock(return_value=ET.fromstring('<MediaContainer size="1" totalSize="1"><Video/></MediaContainer>'))
        plex = Mock()
        plex.get_active_server.return_value = ACTIVE
        plex._get_server.return_value = SimpleNamespace(
            query=query, _token='not-in-urls', _baseurl='http://example.test', machineIdentifier='plex-server',
            library=SimpleNamespace(section=lambda _: section),
        )
        [row] = list(plex_items(plex, 'Movies', 'movie'))
        self.assertEqual([call.args[0] for call in query.call_args_list], ['movie', 'collection'])
        self.assertEqual(query.call_args_list[0].kwargs['headers'],
                         {'X-Plex-Container-Start': '0', 'X-Plex-Container-Size': '500'})
        section.search.assert_not_called()
        self.assertEqual(row['versions'], [{'height': 1080, 'streams': ['fre']}, {'height': 720, 'streams': ['eng']}])
        [collection] = row['collections']
        self.assertEqual((collection['id'], collection['name']), ('saga', 'Saga'))
        self.assertIn('thumb=%2Fsaga', collection['posterUrl'])
        self.assertEqual(row['webUrl'],
                         'https://app.plex.tv/desktop/#!/server/plex-server/details?key=%2Flibrary%2Fmetadata%2F12')
        self.assertNotIn('not-in-urls', row['posterUrl'])

    def test_plex_rejects_malformed_or_partial_inventory(self):
        section = Mock()
        section.findItems.side_effect = lambda data, **kw: list(data)
        plex = Mock()
        plex.get_active_server.return_value = ACTIVE
        server = plex._get_server.return_value
        server.library.section.return_value = section
        for xml in ('<Error/>', '<MediaContainer offset="1"/>', '<MediaContainer size="1"/>',
                    '<MediaContainer totalSize="1"/>', '<MediaContainer totalSize="bad"/>'):
            with self.subTest(xml=xml), self.assertRaises(AudioInventoryError):
                server.query.return_value = ET.fromstring(xml)
                list(plex_items(plex, 'Movies', 'movie'))

    def test_emby_and_jellyfin_use_audio_streams_and_ignore_virtual_items(self):
        for source in ('emby', 'jellyfin'):
            with self.subTest(source=source):
                provider = Mock(_user_id='user', _api_key='not-in-urls')
                provider.connection_snapshot.return_value = ItemServerConnection('http://example.test/media', 'fixture-key')
                provider.fetch_libraries.return_value = (ACTIVE['libraries'], None)
                episode = {'Id': 'ep', 'Name': 'Premiere', 'SeriesId': 'show', 'SeriesName': 'Show',
                           'SeasonId': 'season', 'ServerId': 'local-server',
                           'IndexNumber': 1, 'ParentIndexNumber': 2, 'MediaStreams': [
                               {'Type': 'Audio', 'Language': 'eng'},
                           ], 'MediaSources': [{'MediaStreams': [
                               {'Type': 'Video', 'Height': 720},
                               {'Type': 'Audio', 'Language': 'fra'}, {'Type': 'Subtitle', 'Language': 'en'},
                           ]}, {'Id': 'another-source', 'MediaStreams': []}]}
                def response(items):
                    return SimpleNamespace(status_code=200, json=lambda: dict(Items=items, TotalRecordCount=len(items)))

                with patch('requests.get', side_effect=[
                    response([{'Id': 'show', 'ProductionYear': 2012, 'ImageTags': {'Primary': 'tag'}}]),
                    response([episode, {'Id': 'not-owned', 'LocationType': 'Virtual'}]),
                ]) as get:
                    [(rows, total)] = ItemAudioInventory(source, provider).episode_pages('TV', 500, lambda: None)
                    [row] = rows
                    self.assertEqual(total, 2)
                self.assertEqual(row['versions'], [{'height': 720, 'streams': ['fra']}, {'height': None, 'streams': []}])
                self.assertEqual((row['seriesId'], row['season'], row['episode'], row['year']), ('show', 2, 1, 2012))
                self.assertIn(f'source={source}', row['posterUrl'])
                route = '!/item' if source == 'emby' else '/details'
                for field, item_id in [('webUrl', 'ep'), ('seriesWebUrl', 'show'), ('seasonWebUrl', 'season')]:
                    self.assertEqual(row[field],
                                     f'http://example.test/media/web/index.html#{route}?id={item_id}&serverId=local-server')
                query = get.call_args.kwargs['params']
                self.assertEqual(query['ExcludeLocationTypes'], 'Virtual')


class AudioProfileTests(TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('app.services.config_store.data_dir', return_value=folder))
        self.store = {}
        get = patch('app.services.audio_analysis.config_store.get',
                    side_effect=lambda key, default=None: deepcopy(self.store.get(key, default)))
        put = patch('app.services.audio_analysis.config_store.put',
                    side_effect=lambda key, value: self.store.update({key: deepcopy(value)}))
        remove = patch('app.services.audio_analysis.config_store.remove',
                       side_effect=lambda key: self.store.pop(key, None))
        self.addCleanup(get.stop)
        self.addCleanup(put.stop)
        self.addCleanup(remove.stop)
        self.get_config = get.start()
        put.start()
        remove.start()
        self.app = Flask(__name__)
        self.app.register_blueprint(audio_analysis_bp, url_prefix='/api/audio-analysis')
        self.app.plex_service = Mock()
        self.app.plex_service.get_active_server.return_value = ACTIVE
        self.app.schedule_service = ScheduleService()
        self.addCleanup(self.app.schedule_service._scheduler.shutdown, wait=False)
        self.service = self.app.audio_analysis_service = AudioAnalysisService(self.app)
        self.app.schedule_service.init_app(self.app)
        self.client = self.app.test_client()
        self.path = '/api/audio-analysis'

    def create(self, changes=None):
        response = self.client.post(self.path, json=CONFIG | (changes or {}))
        self.assertEqual(response.status_code, 201, response.json)
        return response.json

    def test_profile_list_and_recovery_count_share_one_storage_read(self):
        profile = self.create()
        self.get_config.reset_mock()

        response = self.client.get(self.path)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json['profiles']], [profile['id']])
        self.assertEqual(response.json['recoverableCount'], 0)
        self.get_config.assert_called_once_with(PROFILES_KEY, {})

    def test_configuration_names_are_unique_per_server_across_media_types(self):
        first = self.create()
        second = self.create({'name': 'TV', 'kind': 'tv', 'libraries': ['TV']})
        duplicate = self.client.post(self.path, json=CONFIG | {'name': '  french FILMS  '})
        self.assertEqual(duplicate.json['errorKey'], 'audio.error.duplicateName')
        rename = self.client.put(f"{self.path}/{second['id']}", json=second | {'name': first['name']})
        self.assertEqual(rename.json['errorKey'], 'audio.error.duplicateName')
        self.assertEqual(self.client.get(f"{self.path}/{second['id']}").json['profile']['name'], 'TV')
        self.assertEqual(self.client.put(f"{self.path}/{first['id']}", json=CONFIG).status_code, 200)

    @patch('app.services.audio_analysis.plex_items')
    def test_profile_snapshots_are_independent_and_survive_failure_and_edits(self, inventory):
        first = self.create()
        second = self.create({'name': 'Other'})
        first_url = f"{self.path}/{first['id']}"
        inventory.return_value = iter([{
            'id': '1', 'title': 'Title', 'seriesId': None, 'collections': [], 'versions': [{'streams': ['fr', 'en']}],
        }])
        self.service.start('plex', ACTIVE, first['id'], scheduled=True)
        self.assertIsNone(self.client.get(f"{self.path}/{second['id']}").json['result'])
        original = self.client.get(first_url).json['result']
        self.assertEqual(original['settings']['preferred'], 'fr')
        self.assertEqual(original['rows'][0]['status'], 'compliant')
        self.assertEqual(self.client.put(first_url, json=CONFIG | {'preferred': 'de'}).status_code, 200)
        inventory.side_effect = OSError('private.invalid/?X-Plex-Token=secret')
        with self.assertLogs('app.services.storage_errors') as logs:
            self.service.start('plex', ACTIVE, first['id'], scheduled=True)
        failed = self.client.get(first_url).json
        self.assertEqual(failed['errorKey'], 'audio.error.plex')
        self.assertEqual(failed['lastRun']['errorKey'], 'audio.error.plex')
        self.assertIn('operation=audio.inventory category=plex', str(logs.output))
        self.assertNotIn('private.invalid', str(logs.output) + str(failed))
        self.assertTrue(failed['error'])
        self.assertEqual(failed['result'], original)
        self.assertEqual(failed['profile']['preferred'], 'de')
        self.assertEqual(failed['lastRun']['status'], 'failed')
        self.assertEqual(failed['lastRun']['trigger'], 'scheduled')
        self.assertIsNone(failed['progress'])
        self.assertEqual(self.client.put(f'{first_url}/exclusions', json={
            'key': 'item/1', 'excluded': True,
        }).json, {'item/1': 'Title'})
        self.assertEqual(self.client.put(f'{first_url}/exclusions', json={
            'key': 'item/1', 'excluded': False,
        }).json, {})

    @expected_storage('audio.inventory', 'plex')
    def test_plex_short_pages_optional_artwork_and_failed_refresh(self):
        profile = self.create()
        url = f"{self.path}/{profile['id']}"
        server = self.app.plex_service._get_server.return_value
        server._token, server.machineIdentifier = 'fixture', 'local'
        section = server.library.section.return_value
        section._buildSearchKey.side_effect = lambda libtype: libtype

        def parse(data, initpath):
            return [SimpleNamespace(ratingKey=item.get('id'), title='Test', thumb=None,
                                    collections=[SimpleNamespace(tag='Saga')], media=[],
                                    isPartialObject=lambda: False) for item in data]

        starts = []

        def fetch(key, headers):
            if key == 'collection':
                return ET.fromstring('<MediaContainer totalSize="1"/>')
            start = int(headers['X-Plex-Container-Start'])
            starts.append(start)
            return ET.fromstring(f'<MediaContainer totalSize="2" offset="{start}"><Video id="{start+1}"/></MediaContainer>')

        section.findItems.side_effect = parse
        server.query.side_effect = fetch
        self.service.start('plex', ACTIVE, profile['id'], scheduled=True)
        previous = self.client.get(url).json['result']
        self.assertEqual(starts, [0, 1])
        self.assertEqual([row['id'] for row in previous['rows']], ['1', '2'])
        self.assertEqual(previous['rows'][0]['collections'], [dict(id='saga', name='Saga')])
        self.assertEqual(self.client.put(url + '/exclusions', json=dict(key='collection/saga', excluded=True)).json,
                         {'collection/saga': 'Saga'})
        for page in ('<MediaContainer totalSize="2"/>',
                     '<MediaContainer totalSize="2"><Video id="1"/></MediaContainer>'):
            with self.subTest(page=page):
                server.query.side_effect = [fetch('movie', {'X-Plex-Container-Start': '0'}),
                                            ET.fromstring('<MediaContainer totalSize="0"/>'), ET.fromstring(page)]
                self.service.start('plex', ACTIVE, profile['id'], scheduled=True)
                failed = self.client.get(url).json
                self.assertEqual(failed['lastRun']['status'], 'failed')
                self.assertEqual(failed['result'], previous)

    def test_independent_schedules_restore_and_are_removed_with_profiles(self):
        schedule = {'preset': 'weekly', 'day': 'thu', 'hour': 5, 'minute': 30, 'zone': 'UTC'}
        one = self.create({'schedule': schedule})
        two = self.create({'name': 'Daily', 'schedule': schedule | {'preset': 'daily'}})
        scheduler = self.app.schedule_service
        self.assertEqual(len(scheduler._scheduler.get_jobs()), 2)
        self.assertIsNotNone(one['nextRunAt'])
        self.assertEqual(self.client.delete(f"{self.path}/{one['id']}").status_code, 204)
        self.assertEqual([job.id for job in scheduler._scheduler.get_jobs()], [f"audio_scan_{two['id']}"])
        restored = ScheduleService()
        self.addCleanup(restored._scheduler.shutdown, wait=False)
        restored.init_app(self.app)
        self.assertEqual([job.id for job in restored._scheduler.get_jobs()], [f"audio_scan_{two['id']}"])

    def test_rejects_malformed_settings_and_prevents_another_server_reading_profiles(self):
        for changes in ({'kind': []}, {'preferred': {}}, {'required': [{}]}, {'libraries': ['TV']}):
            with self.subTest(changes=changes):
                self.assertEqual(self.client.post(self.path, json=CONFIG | changes).status_code, 400)
        profile = self.create()
        self.app.plex_service.get_active_server.return_value = ACTIVE | {'server': 'Different server'}
        self.assertEqual(self.client.get(self.path).json['profiles'], [])
        response = self.client.get(f"{self.path}/{profile['id']}")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json['errorKey'], 'audio.error.notFound')

    def test_language_picker_can_find_and_restore_a_language_outside_the_standard_list(self):
        standard = self.client.get(self.path).json['languages']
        self.assertIn({'code': 'fr', 'name': 'French'}, standard)
        self.assertFalse(any(language['code'] == 'yue' for language in standard))
        matches = self.client.get(f'{self.path}/languages', query_string={'query': 'Yue'}).json
        self.assertTrue(any(language['code'] == 'yue' and language['name'] != 'yue' for language in matches))
        self.create({'preferred': 'yue'})
        saved = self.client.get(self.path).json['languages']
        self.assertTrue(any(language['code'] == 'yue' for language in saved))

    def test_same_server_with_different_credentials_cannot_read_audio_profiles(self):
        self.app.plex_service.get_active_server.return_value = ACTIVE | {'token': 'first-account'}
        profile = self.create()
        self.app.plex_service.get_active_server.return_value = ACTIVE | {'token': 'second-account'}
        self.assertEqual(self.client.get(self.path).json['profiles'], [])
        self.assertEqual(self.client.get(f"{self.path}/{profile['id']}").json['errorKey'], 'audio.error.notFound')

    def test_recovery_copies_legacy_rules_and_schedule_without_history(self):
        schedule = {'preset': 'weekly', 'day': 'thu', 'hour': 5, 'minute': 30, 'zone': 'UTC'}
        old = self.create({'schedule': schedule})
        old_profile = self.store[PROFILES_KEY][old['id']]
        old_profile['exclusions'] = {'item/1': 'Private title'}
        self.store[result_key(old['id'])] = {'rows': [{'title': 'Private title'}]}
        self.app.plex_service.get_active_server.return_value = ACTIVE | {'token': 'fixture-account'}
        profiles = self.client.get(self.path).json
        self.assertEqual(profiles['profiles'], [])
        self.assertEqual(profiles['recoverableCount'], 1)
        recovered = self.client.post(f'{self.path}/recover').json['profiles'][0]
        self.assertNotEqual(recovered['id'], old['id'])
        self.assertEqual(recovered['schedule'], schedule)
        self.assertEqual(recovered['required'], old['required'])
        self.assertEqual(recovered['exclusions'], {})
        self.assertIsNone(self.client.get(f"{self.path}/{recovered['id']}").json['result'])
        self.assertEqual(self.client.get(f"{self.path}/{old['id']}").json['errorKey'], 'audio.error.notFound')
        self.assertEqual(self.client.post(f'{self.path}/recover').json['profiles'], [])
        self.assertEqual([job.id for job in self.app.schedule_service._scheduler.get_jobs()],
                         [f"audio_scan_{recovered['id']}"])
        self.assertIn(result_key(old['id']), self.store)

    def test_recovery_after_key_rotation_keeps_account_results_and_exclusions_separate(self):
        schedule = {'preset': 'weekly', 'day': 'thu', 'hour': 5, 'minute': 30, 'zone': 'UTC'}
        old_connection = ACTIVE | {'token': 'old-fixture-key'}
        self.app.plex_service.get_active_server.return_value = old_connection
        old = self.create({'schedule': schedule})
        old_profile = self.store[PROFILES_KEY][old['id']]
        old_profile.pop('serverIdentity')  # Simulate a profile saved before rotation recovery existed.
        old_profile['exclusions'] = {'item/1': 'Private title'}
        old_result = {'rows': [{'title': 'Private title', 'languages': ['fr'], 'missing': []}]}
        self.store[result_key(old['id'])] = old_result
        self.service.remember_connection('plex')

        self.app.plex_service.get_active_server.return_value = old_connection | {'serverUrl': 'http://other.test'}
        self.assertEqual(self.client.get(self.path).json['recoverableCount'], 0)
        self.app.plex_service.get_active_server.return_value = old_connection | {'token': 'rotated-fixture-key'}
        self.assertEqual(self.client.get(self.path).json['recoverableCount'], 1)
        self.assertEqual(self.client.get(f"{self.path}/{old['id']}").json['errorKey'], 'audio.error.notFound')
        copied = self.client.post(f'{self.path}/recover').json['profiles'][0]
        self.assertEqual(copied['schedule'], schedule)
        self.assertIsNotNone(copied['nextRunAt'])
        self.assertEqual(copied['exclusions'], {})
        self.assertNotIn('serverIdentity', copied)
        self.assertIsNone(self.client.get(f"{self.path}/{copied['id']}").json['result'])
        self.assertEqual(self.client.post(f'{self.path}/recover').json['profiles'], [])

        self.app.plex_service.get_active_server.return_value = old_connection | {'token': 'third-fixture-key'}
        self.assertEqual(self.client.get(self.path).json['recoverableCount'], 1)
        self.app.plex_service.get_active_server.return_value = old_connection
        self.assertEqual(self.client.get(self.path).json['recoverableCount'], 0)
        status = self.client.get(f"{self.path}/{old['id']}").json
        self.assertEqual(status['result'], old_result)
        self.assertEqual(status['profile']['exclusions'], {'item/1': 'Private title'})

    @patch('app.services.audio_analysis.plex_items')
    def test_only_one_audio_scan_runs_and_a_queued_scan_can_be_cancelled(self, inventory):
        first = self.create()
        second = self.create({'name': 'Queued'})
        first_url = f"{self.path}/{first['id']}"
        second_url = f"{self.path}/{second['id']}"
        started, proceed = Event(), Event()

        def blocked(*args, **kwargs):
            started.set()
            proceed.wait(2)
            return []

        inventory.side_effect = blocked
        self.assertEqual(self.client.post(f'{first_url}/scan').status_code, 202)
        try:
            self.assertTrue(started.wait(1))
            self.assertEqual(self.client.post(f'{second_url}/scan').status_code, 202)
            self.assertEqual(self.client.get(second_url).json['progress']['phase'], 'queued')
            monitored = self.client.get(second_url, query_string={'paged': 'true', 'monitor': 'true'}).json
            self.assertEqual(monitored['progress']['trigger'], 'manual')
            self.assertIsNone(monitored['result'])
            self.assertEqual(self.client.delete(f'{second_url}/scan').status_code, 202)
            self.assertEqual(self.client.get(second_url).json['lastRun']['status'], 'cancelled')
        finally:
            proceed.set()
        deadline = monotonic() + 2
        while self.client.get(first_url).json['progress'] and monotonic() < deadline:
            sleep(0.01)
        inventory.assert_called_once()

    @patch('app.services.audio_analysis.plex_items')
    def test_saved_results_include_labels_for_rare_reported_languages(self, inventory):
        profile = self.create({'preferred': 'en'})
        inventory.return_value = iter([{
            'id': '1', 'title': 'Movie', 'seriesId': None, 'collections': [], 'versions': [{'streams': ['war']}],
        }])
        self.service.start('plex', ACTIVE, profile['id'], scheduled=True)
        status = self.client.get(f"{self.path}/{profile['id']}").json
        self.assertEqual(status['result']['rows'][0]['languages'], ['war'])
        self.assertEqual(status['result']['rows'][0]['status'], 'issues')
        self.assertIn({'code': 'war', 'name': 'Waray (Philippines)'}, status['languageLabels'])
        self.assertNotIn('languageLabels', self.client.get(f"{self.path}/{profile['id']}?summary=true").json)

    @patch('app.services.audio_analysis.plex_items')
    def test_cancellation_reports_item_progress_and_keeps_the_last_success(self, inventory):
        profile = self.create()
        url = f"{self.path}/{profile['id']}"
        row = {'id': '1', 'title': 'Movie', 'seriesId': None, 'collections': [], 'versions': [{'streams': ['fr', 'en']}]}
        inventory.return_value = iter([deepcopy(row)])
        self.service.start('plex', ACTIVE, profile['id'], scheduled=True)
        original = self.client.get(url).json['result']
        reached, proceed = Event(), Event()

        def blocked(*args, report_total, check):
            report_total(2)
            yield deepcopy(row)
            reached.set()
            if proceed.wait(timeout=3):
                yield deepcopy(row) | {'id': '2'}

        inventory.side_effect = blocked
        self.assertEqual(self.client.post(f'{url}/scan').status_code, 202)
        try:
            self.assertTrue(reached.wait(timeout=2))
            progress = self.client.get(url).json['progress']
            self.assertEqual(progress['itemsProcessed'], 1)
            self.assertEqual(progress['libraryItemsTotal'], 2)
            self.assertEqual(self.client.delete(f'{url}/scan').status_code, 202)
            self.assertTrue(self.client.get(url).json['progress']['cancelling'])
        finally:
            proceed.set()
        deadline = monotonic() + 2
        while monotonic() < deadline:
            status = self.client.get(url).json
            if not status['progress']:
                break
            sleep(.01)
        self.assertEqual(status['result'], original)
        self.assertIsNone(status['error'])
        self.assertEqual(status['lastRun']['status'], 'cancelled')

