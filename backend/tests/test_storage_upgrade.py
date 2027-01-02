"""Mixed-generation data directory from an installation with SQLite exclusions."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from app.services import audio_store, config_store as config, exclusion_store, movie_store
from app.services.tmdb_service import TmdbService
from app.services.tvdb_service import TvdbService


class StorageUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, _DATA_DIR=str(self.root), _cache=None,
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _fernet=Fernet(Fernet.generate_key()), _episode_views={}))
        config.save({'ignored_movies': [42]})
        exclusion_store.migrate()

    def legacy(self, key, value):
        (self.root / (key + '.json')).write_text(json.dumps(value), encoding='utf-8')

    def test_nineteen_legacy_files_upgrade_twice_without_a_rescan(self):
        scope = 'a' * 64
        profiles = {}
        for digit in '123':
            pid = digit * 32
            kind, library = ('tv', 'Series') if digit == '3' else ('movie', 'Films')
            settings = dict(kind=kind, libraries=[library])
            profiles[pid] = dict(id=pid, scope=scope, name='Profile ' + digit,
                                 schedule={'enabled': True}, **settings)
            row = dict(id=digit, title='Item', library=library, languages=['fr'], missing=['en'])
            if kind == 'tv':
                row.update(seriesId='1', seriesTitle='Series', season=1, episode=1)
            self.legacy('audio_scan_result_' + pid, dict(settings=settings, rows=[row]))
        self.legacy('audio_scan_profiles', profiles)
        self.legacy('last_scan', dict(gaps=[{'id': 1}]))
        self.legacy('last_tv_scan', dict(gaps=[{'id': 2}]))
        self.legacy('tv_completeness_results', {scope: dict(shows=[{'id': 3}])})
        self.legacy('tmdb_cache', dict(movie_collection={'1': dict(value=4, at=time.time())}))
        self.legacy('tvdb_cache', dict(series={'2': dict(value={'id': 2}, at=time.time())}))

        def pair(key, value):
            self.legacy(key, value)
            self.legacy(key + '.mirror', value)

        for key in ('scan_history', 'scan_history_' + scope, 'last_scan_' + scope,
                    'last_tv_scan_tvdb_' + scope, 'tv_completeness_results_' + scope):
            rows = movie_store.Rows([{'id': 99}])
            data = dict(shows=rows) if key.startswith('tv_') else dict(gaps=rows, provider='tvdb')
            movie_store.publish(self.root, key, [data] if key.startswith('scan_history') else data, pair)
        self.assertEqual(len(list(self.root.glob('*.json'))), 19)
        keep = self.root / 'personal.json'
        keep.write_bytes(b'leave alone')
        snapshots = None
        for _ in range(2):
            config._cache = None
            config.recover_storage()
            tmdb = TmdbService('http://lab.invalid', 'http://lab.invalid')
            tvdb = TvdbService('http://lab.invalid')
            with closing(tmdb._session), closing(tvdb._session), closing(tmdb._movie_db.db), closing(tvdb._disk):
                self.assertEqual(tmdb._memberships([1]), {1: 4})
                self.assertEqual(tvdb._cached('series', 2), {'id': 2})
            self.assertEqual(config.get('ignored_movies'), [42])
            self.assertEqual(list(config.get('last_scan')['gaps']), [{'id': 1}])
            self.assertEqual(list(config.get('last_tv_scan')['gaps']), [{'id': 2}])
            for key in ('scan_history', 'scan_history_' + scope):
                self.assertEqual(list(config.get(key)[0]['gaps']), [{'id': 99}])
            for key in ('last_scan_', 'last_tv_scan_tvdb_'):
                self.assertEqual(list(config.get(key + scope)['gaps']), [{'id': 99}])
            self.assertEqual(list(config.get('tv_completeness_results_' + scope)['shows']), [{'id': 99}])
            saved = config.get('audio_scan_profiles')
            self.assertEqual(set(saved), set(profiles))
            current = {pid: profile['snapshot'] for pid, profile in saved.items()}
            if snapshots is not None:
                self.assertEqual(current, snapshots)
            snapshots = current
            for pid, profile in saved.items():
                self.assertTrue(profile['schedule']['enabled'])
                with audio_store.read(profile) as (_, rows):
                    self.assertEqual([r['id'] for r in rows], [pid[0]])
            self.assertEqual(keep.read_bytes(), b'leave alone')
            self.assertEqual(list(self.root.glob('*.json')), [keep])
            for path in self.root.rglob('*.sqlite3'):
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                    self.assertEqual(db.execute('PRAGMA quick_check').fetchall(), [('ok',)], path)
