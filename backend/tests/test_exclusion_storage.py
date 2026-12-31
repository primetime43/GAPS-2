import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import config_store as config, exclusion_store as store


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
        from app.services import orphans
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
        from app.services import orphans
        store.migrate()
        config.put('preferences', {'orphanCleanup': 'automatic'})
        owner = 'episodes/s'
        for generation in ('a', 'a', 'b'):
            orphans.finish(orphans.begin(owner), generation, ['TV'], {'42'})
            self.assertEqual('42' in config.episode_rules('s'), generation == 'a')
        self.assertEqual(len(config.episode_rules('s')), 599)
        self.assertFalse(orphans.marks(owner))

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
