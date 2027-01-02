import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import audio_store, config_store as config, exclusion_store as store
from app.services import orphans
from app.services.media_servers import server_scope
from app.services.tv_completeness import TvCompletenessService
from docker_updater import Updater


class ExclusionStorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / 'exclusions.sqlite3'
        self.enterContext(patch.multiple(config, _DATA_DIR=folder.name, _cache=None,
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _fernet=Fernet(Fernet.generate_key()), _episode_views={}))
        self.rules = {str(i): {'tmdbId': i, 'name': 'Secret title'} for i in range(600)}
        config.save({'ignored_movies': [1, 2], config._EPISODE_KEY: {'s': self.rules}})
        config.put(store.AUDIO, {'p': dict(id='p', scope='s', exclusions={'item/1': 'Secret title'})})

    def test_import_restart_and_removal(self):
        store.migrate()
        self.assertNotIn(b'Secret title', self.db.read_bytes())
        self.assertNotIn(config._EPISODE_KEY, config.load())
        legacy = self.root / 'audio_scan_profiles.json'
        self.assertTrue(legacy.exists())
        self.assertNotIn('exclusions', store.Catalog(self.root, 'audio').verify()['p'])
        self.assertEqual(config.get('ignored_movies'), [1, 2])
        config.put('ignored_movies', [2])
        previous = config.episode_rules('s')
        self.assertEqual(len(previous), 600)
        self.assertTrue(config.update_episode_rule('s', previous, '2', None))
        self.assertFalse(config.update_episode_rule('s', previous, '3', None))
        profiles = config.get(store.AUDIO)
        self.assertEqual(profiles['p']['exclusions'].pop('item/1'), 'Secret title')
        config.put(store.AUDIO, profiles)
        config._cache = None
        store.migrate()
        self.assertFalse(legacy.exists())
        self.assertEqual(config.get('ignored_movies'), [2])
        self.assertNotIn('2', config.episode_rules('s'))
        self.assertEqual(config.get(store.AUDIO)['p']['exclusions'], {})

    def test_deployed_updater_rollback_and_retry(self):
        # Freeze the list used by the already deployed helper, independently
        # of files that a future updater might also back up.
        files = ('config.enc', '.config.key', 'last_scan.json', 'last_tv_scan.json', 'scan_history.json')
        self.enterContext(patch('docker_updater.DATA_FILES', files))
        helper = SimpleNamespace(data=self.root)
        backup = self.root / 'backup'
        original = config.get(store.AUDIO)
        legacy = self.root / 'audio_scan_profiles.json'
        raw = legacy.read_bytes()
        Updater.backup(helper, backup)
        config.recover_storage()
        self.assertTrue(config.exclusion_token())
        self.assertEqual(config.get(store.AUDIO), original)
        Updater.restore(helper, backup)
        config._cache = None
        # Read exactly what the old build sees without consulting SQLite.
        restored = config.load()
        self.assertNotIn(store.MARKER, restored)
        self.assertEqual(restored[config._EPISODE_KEY]['s'], self.rules)
        self.assertEqual(restored['ignored_movies'], [1, 2])
        self.assertEqual(legacy.read_bytes(), raw)
        self.assertEqual(config._sidecar_get(store.AUDIO, None), original)
        original['p'].update(name='Edited after rollback', exclusions={'item/2': 'Other'})
        config._sidecar_write(store.AUDIO, original)
        config.put('ignored_movies', [3])
        config.recover_storage()
        self.assertTrue(config.exclusion_token())
        self.assertEqual(config.get(store.AUDIO), original)
        self.assertEqual(config.get('ignored_movies'), [3])
        self.assertEqual(dict(config.episode_rules('s')), self.rules)
        self.assertTrue(legacy.exists())
        config.recover_storage()
        self.assertFalse(legacy.exists())
        self.assertFalse((self.root / 'exclusions.pending').exists())
        self.assertEqual(config.get(store.AUDIO), original)

    def test_worker_restarts_wait_for_updater_confirmation(self):
        control = self.root / 'control'
        self.enterContext(patch.dict(os.environ, GAPS_UPDATES_DIR=str(control)))
        legacy = self.root / 'audio_scan_profiles.json'
        store.migrate()
        for state in ('restarting', 'checking', 'rolling-back', 'done'):
            store.write_json(control / 'status.json', {'state': state})
            config._cache = None
            store.migrate()
            self.assertEqual(legacy.exists(), state != 'done')
            self.assertEqual((self.root / 'exclusions.pending').exists(), state != 'done')

    def test_audio_scan_survives_rollback_and_is_reimported_with_its_profile(self):
        pid = 'a' * 32
        settings = dict(kind='movie', libraries=['Films'])
        profile = dict(id=pid, scope='s', exclusions={'item/1': 'Title'}, **settings)
        item = dict(id='1', title='Title', library='Films', languages=['fr'], missing=['en'])
        config.put(store.AUDIO, {pid: profile})
        key = 'audio_scan_result_' + pid
        config.put(key, dict(settings=settings, rows=[item]))
        original = config.load()
        config.recover_storage()
        self.assertIn('snapshot', config.get(store.AUDIO)[pid])
        config.save(original)
        self.assertEqual(config._sidecar_get(key, None)['rows'], [item])
        config.recover_storage()
        config.recover_storage()
        saved = config.get(store.AUDIO)[pid]
        self.assertEqual(saved['exclusions'], profile['exclusions'])
        with audio_store.read(saved) as (_, rows):
            self.assertEqual(list(rows), [item])
        self.assertFalse((self.root / (key + '.json')).exists())

    def test_restored_config_cannot_claim_unrelated_or_unverified_database(self):
        original = config.load()
        store.migrate()
        token = config.exclusion_token()
        receipt = self.root / 'exclusions.pending'
        config.save(original)
        before = self.db.read_bytes()
        store.write_json(receipt, 'invalid')
        with self.assertRaisesRegex(ValueError, 'Unclaimed'):
            store.migrate()
        receipt.unlink()
        with self.assertRaisesRegex(ValueError, 'Unclaimed'):
            store.migrate()
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(config.load(), original)
        with store.connection(token) as db:
            self.assertEqual(store.read(db, 'episodes/s', {}), self.rules)

    def test_rollback_after_interrupted_activation_preserves_audio_rules(self):
        before = config.load()
        original = config.get(store.AUDIO)
        save = config.save

        def interrupt(data):
            if store.MARKER in data:
                raise OSError('disk full')
            save(data)

        with patch.object(config, 'save', side_effect=interrupt):
            with self.assertRaises(OSError):
                store.migrate()
        self.assertEqual(config.get(store.AUDIO), original)
        config.save(before)
        store.migrate()
        self.assertEqual(config.get(store.AUDIO), original)
        self.assertEqual(dict(config.episode_rules('s')), self.rules)

    @expected_logs(
        'app.services.metadata_store',
        'Restored profiles.sqlite3 from its verified peer',
        'Restored profiles.mirror.sqlite3 from its verified peer',
    )
    def test_profile_recovery_retains_schedule_and_encrypted_exclusions(self):
        profiles = config.get(store.AUDIO)
        profiles['p'].update(schedule={'enabled': True}, snapshot='run', name='Films')
        config.put(store.AUDIO, profiles)
        store.migrate()
        catalog = store.Catalog(self.root, 'audio')
        for path in (catalog.primary, catalog.mirror):
            self.assertNotIn(b'Secret title', path.read_bytes())
        catalog.primary.write_bytes(b'broken')
        store.migrate()
        self.assertEqual(config.get(store.AUDIO), profiles)
        catalog.mirror.unlink()
        store.migrate()
        self.assertEqual(catalog.verify(), store.stripped(profiles))
        self.assertTrue(catalog.mirror.exists())

    def test_interrupted_profile_transfer_retries_before_exclusion_activation(self):
        before = config.get(store.AUDIO)
        legacy = self.root / 'audio_scan_profiles.json'
        with patch.object(store.Catalog, 'write', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                store.migrate()
        self.assertTrue(legacy.exists())
        self.assertIsNone(config.exclusion_token())
        self.assertEqual(config.get(store.AUDIO), before)
        store.migrate()
        self.assertEqual(config.get(store.AUDIO), before)
        self.assertTrue(legacy.exists())
        store.migrate()
        self.assertFalse(legacy.exists())
        config.put(store.AUDIO, {})
        store.migrate()
        self.assertEqual(config.get(store.AUDIO), {})

    def test_manual_cleanup_is_scoped_and_rejects_stale_preview(self):
        store.migrate()
        owner = 'audio/s/p'
        start = orphans.begin(owner)
        orphans.finish(start, 'one', ['TV'], {'item/1'})
        preview = orphans.listing(owner, 'title')
        self.assertEqual(preview['total'], 1)
        self.assertEqual(orphans.listing(owner, 'other')['total'], 0)
        self.assertFalse(orphans.allow(owner, ['Films']))
        orphans.finish(start, 'two', ['TV'], set())
        self.assertIsNone(orphans.listing(owner, 'title', preview['version']))
        orphans.finish(start, 'three', ['TV'], {'item/1'})
        current = orphans.listing(owner, '')
        self.assertIsNotNone(orphans.listing(owner, '', current['version']))
        self.assertEqual(config.get(store.AUDIO)['p']['exclusions'], {})
        self.assertEqual(len(config.episode_rules('s')), 600)

    def test_automatic_cleanup_needs_distinct_complete_observations(self):
        store.migrate()
        config.put('preferences', {'orphanCleanup': 'automatic'})
        owner = 'episodes/s'
        for generation in ('a', 'a', 'b'):
            orphans.finish(orphans.begin(owner), generation, ['TV'], {'42'})
            self.assertEqual('42' in config.episode_rules('s'), generation == 'a')
        self.assertEqual(len(config.episode_rules('s')), 599)
        self.assertFalse(orphans.marks(owner))

    def _scheduled_scans(self, libraries, populated):
        media = Mock(_api_key='fake')
        active = dict(server='QA', serverUrl='http://lab.invalid',
                      libraries=[dict(title=name, type='show') for name in libraries])
        media.get_active_server.return_value = active
        scope = server_scope('jellyfin', active, media)
        rule = {'100': {'tmdbId': 100, 'name': 'Previous show'}}
        config.save({'preferences': {'orphanCleanup': 'automatic'}, config._EPISODE_KEY: {scope: rule}})
        store.migrate()

        def inventory(name, **kwargs):
            shows = [dict(serverId=name, tmdbId=42, name='Series')] if name in populated else []
            return dict(shows=iter(shows)), None

        def episodes(name, *, sink):
            if name in populated:
                sink.items([dict(SeriesId=name, ParentIndexNumber=1, IndexNumber=1)])
            return {}, None

        media.get_show_inventory.side_effect = inventory
        media.get_library_episodes.side_effect = episodes
        tmdb = Mock(api_key='fake')
        tmdb.get_tv_scan_metadata.return_value = dict(name='Series', seasons=[1], posterUrl=None)
        tmdb.get_tv_season_episodes.return_value = [dict(episode_number=1, air_date='2020-01-01')]
        service = TvCompletenessService(tmdb)

        def scan():
            result, error = service.run_scheduled('jellyfin', media, active, libraries)
            self.assertIsNone(error)
            self.assertEqual(result['checkedCount'], int(bool(populated)))
            self.assertEqual(result['uncheckedCount'], 0)
            return set(config.episode_rules(scope)), orphans.marks('episodes/' + scope)

        return scan

    def test_two_empty_scheduled_inventories_do_not_mark_or_delete(self):
        scan = self._scheduled_scans(['TV'], set())
        for _ in range(2):
            self.assertEqual(scan(), ({'100'}, {}))

    def test_partial_inventory_does_not_count_as_evidence_of_absence(self):
        populated = {'TV'}
        scan = self._scheduled_scans(['Anime', 'TV'], populated)
        for _ in range(2):
            self.assertEqual(scan(), ({'100'}, {}))
        populated.add('Anime')
        rules, marks = scan()
        self.assertEqual(rules, {'100'})
        self.assertEqual(set(marks), {'100'})
        populated.remove('TV')
        self.assertEqual(scan(), (rules, marks))
        populated.add('TV')
        self.assertEqual(scan(), (set(), {}))

    def test_audio_requires_rows_from_every_selected_library_before_cleanup(self):
        store.migrate()
        observation = orphans.begin('audio/s/p')
        with audio_store.build('s', 'a' * 32) as snapshot:
            row = dict(id='2', title='Film', library='Films')
            snapshot.append([(row, json.dumps(row))], 0)
            snapshot.finish({'settings': {}})
            self.assertIsNone(orphans.audio_missing(snapshot, observation, ['Films', 'Anime']))
            self.assertEqual(orphans.audio_missing(snapshot, observation, ['Films']), {'item/1'})

    def test_interrupted_import_and_missing_database(self):
        with patch.object(store, 'write', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                store.migrate()
        self.assertEqual(config.load()[config._EPISODE_KEY]['s'], self.rules)
        store.migrate()
        self.db.unlink()
        with self.assertRaises(sqlite3.Error):
            config.get('ignored_movies')
        self.assertFalse(self.db.exists())
