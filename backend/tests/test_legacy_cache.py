import json
import sqlite3
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import config_store, legacy_cache
from app.services.tmdb_service import TmdbService
from app.services.tvdb_service import TvdbService


class LegacyCacheTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config_store, _DATA_DIR=str(self.root), _cache={}))
        self.enterContext(patch.object(config_store, 'get', side_effect=lambda key, default=None: default))

    def test_partial_tv_import_resumes_and_preserves_newer_metadata(self):
        path = self.root / 'tvdb_cache.json'
        now = time.time()
        path.write_text(json.dumps(dict(series={'5': dict(value={'id': 5}, at=now)})))
        with patch.object(legacy_cache, 'retire'):
            service = TvdbService('http://lab.invalid')
            service._session.close()
            service._disk.close()
        path.write_text(json.dumps(dict(series={str(i): dict(value={'id': 0}, at=now - 2) for i in [5, 6]})))
        tv = TvdbService('http://lab.invalid')
        self.addCleanup(tv._session.close)
        self.addCleanup(tv._disk.close)
        self.assertFalse(path.exists())
        self.assertEqual(tv._cached('series', 5), {'id': 5})
        self.assertEqual(tv._cached('series', 6), {'id': 0})

    def test_movie_import_preserves_combined_ids_and_retries_failed_write(self):
        path = self.root / 'tmdb_cache.json'
        path.write_text(json.dumps(dict(movie_collection={'1': dict(value=4, at=time.time())},
                                        imdb_ids={'1': dict(value='tt1', at=time.time())})))
        for fail in (True, False):
            with patch.object(TmdbService, '_atomic_write_json') if fail else nullcontext():
                service = TmdbService('http://lab.invalid', 'http://lab.invalid')
                self.addCleanup(service._session.close)
                self.addCleanup(service._movie_db.db.close)
                self.assertEqual(path.exists(), fail)
        self.assertEqual(service._memberships([1]), {1: 4})
        ids = json.loads((self.root / 'tmdb_external_ids.json').read_text())
        self.assertEqual(ids['imdb_ids']['1']['value'], 'tt1')

    @expected_logs('app.services.legacy_cache', 'Keeping unreadable cache tvdb_cache.json')
    def test_replaced_invalid_and_uncommitted_inputs_are_kept(self):
        path = self.root / 'tvdb_cache.json'
        path.write_text('{')
        self.assertEqual(legacy_cache.load(path, ['series']), (None, None))
        path.write_text('{"series":{}}')
        _, stamp = legacy_cache.load(path, ['series'])
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('BEGIN')
        legacy_cache.retire(path, stamp, db)
        self.assertTrue(path.exists())
        db.rollback()
        path.write_text('{"series":{"other":{}}}')
        legacy_cache.retire(path, stamp, db)
        self.assertTrue(path.exists())
