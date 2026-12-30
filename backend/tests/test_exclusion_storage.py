import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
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
        self.assertNotIn('exclusions', json.loads((self.root / 'audio_scan_profiles.json').read_text())['p'])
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
        self.assertEqual(config.get('ignored_movies'), [2])
        self.assertNotIn('2', config.episode_rules('s'))
        self.assertEqual(config.get(store.AUDIO)['p']['exclusions'], {})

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
