import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from flask import Flask

from app.blueprints.scan_history import scan_history_bp

from app.services import config_store, movie_store, scan_history
from app.services.media_servers import scan_scope
from app.services.tmdb_service import TmdbService


class MovieStoreTests(TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder, _cache={},
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _KEY_FILE=str(self.root / '.config.key'), _fernet=None))
        token = scan_scope.set('a' * 64)
        self.addCleanup(scan_scope.reset, token)

    def test_reopen_streams_batches_from_pinned_history_after_replacement(self):
        app = Flask(__name__)
        app.register_blueprint(scan_history_bp, url_prefix='/history')
        service = app.tmdb_service = Mock()
        batches = []

        def hydrate(batch):
            batches.append(len(batch))
            return [dict(g, name='hydrated') for g in batch]

        service.hydrate_gaps.side_effect = hydrate
        scan_history.record('movie', ['A'], 1, 1, gaps=movie_store.Rows(
            dict(tmdbId=i, posterUrl=None) for i in range(1001)))
        entry_id = scan_history.load()[0]['id']
        with patch.object(movie_store, 'workspace', side_effect=AssertionError):
            with app.test_client().get('/history/' + entry_id + '/gaps', buffered=False) as response:
                self.assertEqual(batches, [])
                config_store.put('scan_history', [])
                data = response.json
        self.assertEqual(batches, [500, 500, 1])
        self.assertEqual([g['tmdbId'] for g in data['gaps']], list(range(1001)))
        self.assertTrue(all(g['name'] == 'hydrated' for g in data['gaps']))
        service.get_history_posters.assert_not_called()

    def test_late_missing_poster_is_saved_before_download(self):
        app = Flask(__name__)
        app.register_blueprint(scan_history_bp, url_prefix='/history')
        service = app.tvdb_service = Mock()
        service.hydrate_gaps.side_effect = list
        service.get_history_posters.return_value = {501: 'image'}
        scan_history.record('tv', ['TV'], 1, 1, gaps=movie_store.Rows(
            [dict(tvdbId=i, posterUrl=None) for i in range(1, 501)] + [dict(tvdbId=501)]))
        entry_id = scan_history.load()[0]['id']
        with app.test_client().get('/history/' + entry_id + '/gaps', buffered=False) as response:
            service.get_history_posters.assert_called_once_with([501])
            self.assertTrue(scan_history.get_by_id(entry_id)['gaps'].has_stored_posters())
            self.assertEqual(response.json['gaps'][-1]['posterUrl'], 'image')

    def test_interrupted_publish_preserves_legacy_then_old_reader(self):
        key = 'last_scan'
        old = dict(gaps=[1])
        config_store.put(key, old)
        path = self.root / ('last_scan_' + 'a' * 64 + '.json')
        first = dict(gaps=movie_store.Rows(range(1001)))
        with patch.object(config_store.os, 'replace', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                config_store.put(key, first)
        self.assertEqual(config_store.get(key), old)
        self.assertFalse(list(self.root.glob('*.tmp')))
        self.assertFalse(list(self.root.glob('*.sqlite3')))
        config_store.put(key, first)
        self.assertEqual(json.loads(path.read_text()), old)
        reader = config_store.get(key)['gaps']
        config_store.put(key, dict(gaps=movie_store.Rows([2])))
        self.assertEqual(list(reader), list(range(1001)))
        self.assertEqual(config_store.get(key)['gaps'], [2])
        self.assertEqual(len(list(self.root.glob('*.sqlite3'))), 2)
        del reader
        config_store.put(key, dict(gaps=movie_store.Rows([3])))
        self.assertEqual(len(list(self.root.glob('*.sqlite3'))), 1)

    def test_invalid_second_array_leaves_no_orphan_or_partial_update(self):
        config_store.put('last_scan', dict(gaps=movie_store.Rows([1])))
        paths = set(self.root.iterdir())
        broken = movie_store.Rows([2])
        with broken.db:
            broken.db.execute('UPDATE records SET pos=3')
        with self.assertRaises(OSError):
            config_store.put('last_scan', dict(gaps=movie_store.Rows([3]), owned_keys=broken))
        self.assertEqual(set(self.root.iterdir()), paths)
        self.assertEqual(config_store.get('last_scan')['gaps'], [1])

    def test_poster_recovery_across_batches_keeps_sqlite_history(self):
        scan_history.record('movie', ['A'], 1, 1, gaps=movie_store.Rows(
            dict(tmdbId=i % 2 + 1) for i in range(1001)))
        entry_id = scan_history.load()[0]['id']
        stored = scan_history.get_by_id(entry_id)['gaps']
        calls = []

        def load(ids):
            calls.append(ids)
            scan_history.record('tv', ['TV'], 0, 0)
            return {1: 'poster'}

        result = scan_history.reopen(entry_id, 'movie', 'tmdb', stored, list, load)
        self.assertEqual(calls, [[1, 2]])
        self.assertEqual(result[1000]['posterUrl'], 'poster')
        self.assertNotIn('posterUrl', result[999])
        self.assertNotIn('posterUrl', stored[0])
        self.assertEqual(scan_history.load()[0]['mediaType'], 'tv')
        updated = scan_history.get_by_id(entry_id)['gaps']
        self.assertIsInstance(updated, movie_store.Rows)
        self.assertEqual(updated, result)

    def test_interrupted_legacy_history_import_retries_without_touching_source(self):
        path = self.root / ('scan_history_' + 'a' * 64 + '.json')
        source = [dict(id='abc', gaps=[dict(name='film "été"' * 9000), dict(tmdbId=7)], missing=2)]
        path.write_text(json.dumps(source, ensure_ascii=False), encoding='utf-8')
        original = path.read_bytes()
        with patch.object(config_store.os, 'replace', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                scan_history.load()
        self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(scan_history.load(include_gaps=True), source)
        self.assertIsNotNone(scan_history.get_by_id('abc')['gaps'].path)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(list(self.root.glob('*.sqlite3'))), 1)

    def test_invalid_legacy_history_does_not_activate_or_overwrite(self):
        path = self.root / ('scan_history_' + 'a' * 64 + '.json')
        for raw in ('[{"gaps":[{}]}', '[{"gaps":[{},]}]', '[{"gaps":{}}]', '[] trailing'):
            path.write_text(raw)
            with self.assertRaises(OSError):
                scan_history.load()
            self.assertEqual(list(self.root.iterdir()), [path])

    def test_account_boundary_and_missing_file_never_becomes_empty(self):
        config_store.put('last_scan', dict(gaps=movie_store.Rows([1])))
        doc = config_store.get('last_scan')
        token = scan_scope.set('b' * 64)
        try:
            self.assertIsNone(config_store.get('last_scan'))
            with self.assertRaises(OSError):
                config_store.put('last_scan', doc)
        finally:
            scan_scope.reset(token)
        doc['gaps'].path.unlink()
        with self.assertRaises(OSError):
            config_store.get('last_scan')

    def test_mixed_history_lists_do_not_read_rows(self):
        for i in range(3):
            scan_history.record('movie', ['A'], 1, 1, gaps=movie_store.Rows([dict(tmdbId=i, year='2000')]))
        with patch.object(movie_store.Rows, '__iter__', side_effect=AssertionError):
            scan_history.record('tv', ['TV'], 0, 0)
            entries = scan_history.load()
            self.assertEqual(len(entries), 4)
            self.assertTrue(entries[1]['hasGaps'])
        self.assertEqual(scan_history.get_by_id(entries[1]['id'])['gaps'][0]['tmdbId'], 2)

    def test_warm_collection_and_hydration_survive_restart_and_clear(self):
        def service():
            instance = TmdbService('http://lab.invalid', 'image')
            self.addCleanup(instance._session.close)
            self.addCleanup(instance._movie_db.db.close)
            return instance

        first = service()
        with patch.object(first, '_movie_lookup', side_effect=[
            dict(belongs_to_collection=dict(id=5)),
            dict(name='Saga', parts=[dict(id=2, title='Second', release_date='2000-01-01', poster_path='/p')]),
        ]):
            self.assertEqual(first.find_gaps_for_movie('fixture', 1, {1})[0][0]['tmdbId'], 2)
        first._save_collection_cache()
        other = service()
        with patch.object(other, '_movie_lookup', side_effect=AssertionError):
            self.assertEqual(other.find_gaps_for_movie('fixture', 1, {1})[0][0]['tmdbId'], 2)
            self.assertEqual(other.hydrate_gaps([dict(tmdbId=2)])[0]['posterUrl'], 'image/p')
        other.clear_cache()
        self.assertEqual(other.hydrate_gaps([dict(tmdbId=2)]), [dict(tmdbId=2)])
        self.assertEqual(other._memberships([1]), {})

    def test_idless_merge_preserves_all_libraries_in_first_seen_order(self):
        movie = dict(name='A', year=2000)
        data = dict(movies=[movie, movie], tmdbIds=[])
        rows, ids = movie_store.merge({'Z': data, 'B': data}, ['Z', 'B', 'Z'])
        self.assertEqual(list(rows), [dict(movie, libraries=['Z', 'B'])])
        self.assertEqual(ids, set())

    def test_incomplete_page_does_not_replace_inventory(self):
        from app.services.jellyfin_service import JellyfinService
        from types import SimpleNamespace
        media = JellyfinService()
        media._server_url, media._api_key = 'http://lab.invalid', 'fixture'
        media.fetch_libraries = lambda **kwargs: ([dict(id='A', title='Films')], None)
        old = media._movies_cache['Films'] = dict(movies=[], tmdbIds=[])
        def page(items):
            return SimpleNamespace(status_code=200, json=lambda: dict(Items=items, TotalRecordCount=2))
        for last in ([], [dict(Id='one')]):
            with patch('requests.get', side_effect=[page([dict(Id='one')]), page(last)]):
                result, error = media.get_movie_inventory('Films', refresh=True)
            self.assertIsNone(result)
            self.assertTrue(error)
            self.assertIs(media._movies_cache['Films'], old)

    def test_ownership_index_handles_title_fallback_without_loading_cached_rows(self):
        inventory = movie_store.Inventory()
        inventory.add([dict(id=1, name=' ÉTÉ ', year=2000), dict(id=2, tmdbId=88)],
                      lambda item: item['id'], lambda item: item)
        cache = {'Films': inventory.result()}
        with patch.object(movie_store.Rows, '__iter__', side_effect=AssertionError):
            ownership = movie_store.Ownership(cache, ['Films'])
            self.assertIn('été|2000', ownership)
            self.assertIn(88, ownership)
            self.assertNotIn(89, ownership)

    def test_large_cached_collection_is_replayable_after_invalidation(self):
        service = TmdbService('http://lab.invalid', 'image')
        self.addCleanup(service._session.close)
        self.addCleanup(service._movie_db.db.close)
        count = movie_store.BATCH * 2 + 1
        data = dict(name='Large', parts=[dict(id=i) for i in range(count)])
        service._movie_db.save({}, {7: data}, {}, {})
        with patch('app.services.movie_cache.json.loads', side_effect=AssertionError):
            result = service._scan_collections([7])[7]
        service.clear_cache()
        self.assertIsInstance(result['parts'], movie_store.Rows)
        for _ in range(2):
            self.assertEqual(list(result['parts']), data['parts'])

    def test_warm_scan_orders_shared_names_without_network_or_full_collection(self):
        service = TmdbService('http://lab.invalid', 'image')
        self.addCleanup(service._session.close)
        self.addCleanup(service._movie_db.db.close)
        groups = {g: dict(name='Saga', parts=[dict(id=i, title=str(i), release_date='2000-01-01')
                                              for i in range(1100 + g, 99, -2)]) for g in (1, 2)}
        service._movie_db.save({1: 1, 2: 2}, groups, {}, {})
        movies = [dict(tmdbId=i, libraries=[str(i)]) for i in (2, 1)]
        with patch.object(service, '_get_collection', side_effect=AssertionError):
            result = service.find_collection_gaps('fake', movies, movie_store.IdSet([1, 2]))
        self.assertEqual([r['tmdbId'] for r in result.gaps], list(range(100, 1103)))
        self.assertEqual(result.gaps[0]['libraries'], ['2'])
        self.assertEqual(result.gaps[1]['libraries'], ['1'])

    def test_inventory_projection_preserves_editions_and_browse_fields(self):
        inventory = movie_store.Inventory()
        rows = [dict(tmdbId=mid, imdbId=None, tvdbId='7', name='Saga', year='2000',
                     overview='details', posterUrl='/poster') for mid in (17, None, 17, 0, 21)]
        inventory.add(rows, lambda item: None, lambda item: item)
        library = inventory.result()
        self.assertEqual(list(library['movies']), rows)
        self.assertEqual(library['tmdbIds'], [17, 17, 21])
        with patch.object(movie_store.Inventory, '__iter__', side_effect=AssertionError):
            movies, ids = movie_store.merge({'A': library}, ['A'])
        self.assertEqual(ids, {17, 21})
        self.assertEqual([m['tmdbId'] for m in movies], [17, None, 21])
        self.assertTrue(all('overview' not in m for m in movies))
