import json
import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from flask import Flask

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.blueprints.scan_history import scan_history_bp

from app.services import config_store, movie_scan, movie_store, scan_history
from app.services.media_servers import scan_scope
from app.services.tmdb_service import TmdbService


class MovieStoreTests(TestCase):
    def test_batch_read_order_survives_sorted_view_and_large_payload_fallback(self):
        for size in (10, 3000):
            output = movie_scan._Output()
            for i in reversed(range(260)):
                output.add(dict(tmdbId=i, year='2000', collectionName='Saga',
                                name='é' * size if i == 42 else 'name'))
            rows = output.ordered()
            self.addCleanup(rows.db.close)
            self.assertEqual(rows._compact, size == 10)
            self.assertEqual([r['tmdbId'] for r in rows], list(range(260)))
            self.assertEqual(list(rows)[42]['name'], 'é' * size)

    def test_batch_collection_lookup_preserves_empty_partial_and_large_results(self):
        service = TmdbService('http://lab.invalid', 'image')
        self.addCleanup(service._session.close)
        cache = service._movie_db
        self.addCleanup(cache.db.close)
        groups = {1: dict(name='Empty', parts=[]),
                  2: dict(name='Small', parts=[dict(id=12), dict(id=11)]),
                  3: dict(name='Long', parts=[dict(id=13, overview='x' * 9000)])}
        cache.save({}, groups, {}, {})
        with patch.object(cache, 'collection', side_effect=AssertionError):
            self.assertEqual(service._scan_collections([2, 1, 4]), {1: groups[1], 2: groups[2]})
        self.assertEqual(service._scan_collections([3, 2, 1]), groups)

    def test_no_collection_preserves_ownership_without_temporary_result_rows(self):
        service = TmdbService('http://lab.invalid', 'image')
        self.addCleanup(service._session.close)
        self.addCleanup(service._movie_db.db.close)
        movies = [dict(tmdbId=i, libraries=['A']) for i in range(1, 600)]
        service._movie_db.save({m['tmdbId']: None for m in movies}, {}, {}, {})
        owned = movie_store.IdSet()
        with patch.object(service, '_get_collection_id', side_effect=AssertionError), \
                patch.object(movie_store, 'insert_batches', wraps=movie_store.insert_batches) as writes:
            result = service.find_collection_gaps('fake', movies, owned)
        self.assertEqual(result.checked_count, len(movies))
        self.assertEqual(len(owned), len(movies))
        self.assertEqual(list(result.gaps), [])
        self.assertNotIn('INSERT INTO resolved', [call.args[1] for call in writes.call_args_list])

    def test_encoded_stream_preserves_order_across_size_and_row_boundaries(self):
        items = [*range(64), {'text': 'É' * 150000}, None, *range(129)]
        rows = movie_store.Rows.from_encoded((json.dumps(item),) for item in items)
        self.addCleanup(rows.db.close)
        self.assertEqual(len(rows), len(items))
        self.assertEqual(list(rows), items)

    def test_failed_payload_stream_rolls_back_earlier_batches(self):
        db = movie_store.workspace()
        self.addCleanup(db.close)
        db.execute('CREATE TABLE parts (id INTEGER PRIMARY KEY, payload TEXT)')
        with db:
            db.execute("INSERT INTO parts VALUES (0,'published')")
        with self.assertRaises(sqlite3.IntegrityError), db:
            movie_store.insert_payloads(db, 'INSERT INTO parts', ((i, 'new') for i in range(130, -1, -1)))
        self.assertEqual(list(db.execute('SELECT * FROM parts')), [(0, 'published')])

    def test_batch_reads_preserve_nested_values_and_detect_position_holes(self):
        items = [dict(id=i, name='Été, [x]\n"', values=[None, False, i]) for i in range(257)]
        rows = movie_store.Rows(items)
        self.assertEqual(list(rows), items)
        self.assertEqual(list(rows), items)
        rows.db.execute('UPDATE records SET pos=999 WHERE pos=129')
        with self.assertRaises(OSError):
            list(rows)

    def test_late_large_payload_preserves_replayable_rows(self):
        rows = movie_store.Rows(range(501))
        large = {'text': 'é' * 310000}
        rows.extend([large, None])
        self.assertEqual(list(rows), [*range(501), large, None])

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder, _cache={},
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _KEY_FILE=str(self.root / '.config.key'), _fernet=None))
        token = scan_scope.set('a' * 64)
        self.addCleanup(scan_scope.reset, token)

    def test_movie_output_keeps_stable_positions_through_backup_and_reopen(self):
        output = movie_scan._Output()
        items = [dict(collectionName=str(i % 3), year='2000', tmdbId=i % 2, order=i,
                      overview='é' * (300000 if i == 42 else 1)) for i in range(501)]
        for item in items:
            output.add(item)
        expected = sorted(items, key=lambda g: (g['collectionName'], g['year'], g['tmdbId']))
        rows = output.ordered()
        self.assertEqual(list(rows), expected)
        config_store.put('last_scan', {'gaps': rows})
        saved = config_store.get('last_scan')['gaps']
        self.assertEqual(list(saved), expected)
        self.assertEqual(saved.page_by_position([501, 1, 128]), {i: expected[i-1] for i in (501, 1, 128)})

    def test_history_poster_check_does_not_reopen_or_pin_retired_files(self):
        def publish(gap):
            config_store.put('scan_history', [{'gaps': movie_store.Rows([gap])}])
            return config_store.get('scan_history')[0]['gaps']

        rows = publish({'tmdbId': 7, 'posterUrl': None})
        path = rows.path
        self.assertTrue(rows.has_stored_posters())
        del rows
        connect = movie_store.sqlite3.connect

        def metadata_only(database, **kwargs):
            self.assertIn('/history/metadata.sqlite3?', database)
            return connect(database, **kwargs)

        with patch.object(movie_store.sqlite3, 'connect', side_effect=metadata_only):
            self.assertTrue(config_store.get('scan_history')[0]['gaps'].has_stored_posters())
        self.assertFalse(publish({'tmdbId': 7}).has_stored_posters())
        self.assertFalse(path.exists())

    def test_export_releases_cache_only_after_last_reader_even_on_cancel(self):
        config_store.put('scan_history', [{'gaps': movie_store.Rows([{'tmdbId': 7}, {'tmdbId': 8}])}])
        rows = config_store.get('scan_history')[0]['gaps']
        with patch.object(movie_store, '_release_history_cache') as release:
            reader = iter(rows)
            self.assertEqual(next(reader)['tmdbId'], 7)
            export = config_store.get('scan_history')[0]['gaps'].iter_records(export=True)
            self.assertEqual(next(export)['tmdbId'], 7)
            export.close()
            release.assert_not_called()
            self.assertEqual(list(reader), [{'tmdbId': 8}])
            release.assert_called_once_with(rows.path)
            self.assertEqual(len(list(rows)), 2)
            release.assert_called_once()

    def test_cache_hint_only_for_new_large_history_and_fingerprint_files(self):
        gap = {'name': 'x' * (1024 * 1024)}
        with patch.object(movie_store.os, 'POSIX_FADV_DONTNEED', 4, create=True), \
                patch.object(movie_store.os, 'posix_fadvise', create=True) as advise:
            config_store.put('last_scan', {'gaps': movie_store.Rows([gap])})
            config_store.put('scan_history', [{'gaps': movie_store.Rows([{}])}])
            advise.assert_not_called()
            config_store.put('last_scan', {'owned_keys': movie_store.Rows([gap['name']])})
            advise.assert_called_once()
            advise.reset_mock()
            config_store.put('scan_history', [{'gaps': movie_store.Rows([gap])}])
            history = config_store.get('scan_history')
            config_store.put('scan_history', history)
            advise.assert_called_once()
            self.assertEqual(advise.call_args.args[1:], (0, 0, 4))
            self.assertEqual(list(history[0]['gaps']), [gap])

    def test_unsupported_cache_hint_does_not_prevent_history_publication(self):
        gap = {'name': 'x' * (1024 * 1024)}
        with patch.object(movie_store.os, 'POSIX_FADV_DONTNEED', 4, create=True), \
                patch.object(movie_store.os, 'posix_fadvise', create=True, side_effect=OSError) as advise:
            config_store.put('scan_history', [{'gaps': movie_store.Rows([gap])}])
            advise.assert_called_once()
        self.assertEqual(list(config_store.get('scan_history')[0]['gaps']), [gap])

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
        with patch.object(config_store.Catalog, 'write', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                config_store.put(key, first)
        self.assertEqual(config_store.get(key), old)
        self.assertFalse(list(self.root.glob('*.tmp')))
        self.assertFalse(list(self.root.rglob('*.sqlite3')))
        config_store.put(key, first)
        self.assertFalse(path.exists())
        reader = config_store.get(key)['gaps']
        config_store.put(key, dict(gaps=movie_store.Rows([2])))
        self.assertEqual(list(reader), list(range(1001)))
        self.assertEqual(config_store.get(key)['gaps'], [2])
        self.assertEqual(len(list(self.root.rglob('last_scan*.sqlite3'))), 2)
        del reader
        config_store.put(key, dict(gaps=movie_store.Rows([3])))
        self.assertEqual(len(list(self.root.rglob('last_scan*.sqlite3'))), 1)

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
        with patch.object(config_store.Catalog, 'write', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                scan_history.load()
        self.assertEqual([p for p in self.root.rglob('*') if p.is_file()], [path])
        self.assertEqual(scan_history.load(include_gaps=True), source)
        self.assertIsNotNone(scan_history.get_by_id('abc')['gaps'].path)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(list(self.root.rglob('scan_history*.sqlite3'))), 1)

    def test_invalid_legacy_history_does_not_activate_or_overwrite(self):
        path = self.root / ('scan_history_' + 'a' * 64 + '.json')
        for raw in ('[{"gaps":[{}]}', '[{"gaps":[{},]}]', '[{"gaps":{}}]', '[] trailing'):
            path.write_text(raw)
            with self.assertRaises(OSError):
                scan_history.load()
            self.assertEqual([p for p in self.root.rglob('*') if p.is_file()], [path])

    @expected_logs('app.services.metadata_store', 'Restored metadata.sqlite3 from its verified peer')
    @expected_logs(
        'app.services.movie_store',
        'Skipping unusable history entry in scan_history_*',
        cause='InvalidSnapshot: Missing movie result',
    )
    def test_history_recovers_manifest_and_isolates_only_missing_entry(self):
        for i in range(3):
            scan_history.record('movie', ['A'], 1, 1, gaps=movie_store.Rows([dict(tmdbId=i, year='2000')]))
        path = config_store.Catalog(self.root, 'history').primary
        expected = scan_history.load()
        path.write_text('{')
        self.assertEqual(scan_history.load(), expected)
        path.unlink()
        self.assertEqual(scan_history.load(), expected)
        rows = scan_history.get_by_id(expected[1]['id'])['gaps']
        rows.path.unlink()
        self.assertEqual(scan_history.load(), expected[::2])
        scan_history.record('movie', ['A'], 1, 1, gaps=movie_store.Rows([dict(tmdbId=4, year='2000')]))
        self.assertEqual(scan_history.load()[1:], expected[::2])

    @expected_logs('app.services.metadata_store', 'Restored metadata.sqlite3 from its verified peer')
    def test_recover_first_publish_before_and_after_manifest_rename(self):
        key = 'scan_history_' + 'a' * 64
        folder = self.root / 'history'
        folder.mkdir()
        orphan = folder / (key + '.' + 'b' * 32 + '.sqlite3')
        unmarked = folder / (key + '.' + 'c' * 32 + '.sqlite3')
        unmarked.touch()
        for suffix in ('', '.pending', '-journal'):
            Path(str(orphan) + suffix).touch()
        config_store.recover_scans()
        self.assertEqual(list(folder.iterdir()), [unmarked])
        config_store.put('scan_history', [dict(gaps=movie_store.Rows([dict(tmdbId=8)]))])
        path = config_store.get('scan_history')[0]['gaps'].path
        marker = Path(str(path) + '.pending')
        marker.touch()
        config_store.Catalog(self.root, 'history').primary.unlink()
        config_store.recover_scans()
        self.assertFalse(marker.exists())
        self.assertEqual(list(config_store.get('scan_history')[0]['gaps']), [dict(tmdbId=8)])

    def test_startup_migration_resumes_and_preserves_scoped_snapshots(self):
        key = 'scan_history_' + 'a' * 64
        source = self.root / (key + '.json')
        source.write_text(json.dumps([dict(id='legacy', gaps=[dict(tmdbId=2)])]))
        config_store.recover_scans()
        self.assertFalse(source.exists())
        path = scan_history.get_by_id('legacy')['gaps'].path
        self.assertEqual(path.parent.name, 'history')
        path.rename(self.root / path.name)
        config_store.recover_scans()
        config_store.recover_scans()
        self.assertEqual(list(scan_history.get_by_id('legacy')['gaps']), [dict(tmdbId=2)])
        self.assertEqual(len(list(self.root.rglob('scan_history*.sqlite3'))), 1)

    @expected_logs(
        'app.services.movie_store',
        'History compression deferred for scan_history_*.sqlite3',
        cause='OSError: full',
    )
    def test_migrate_v1_history_only_when_not_pinned(self):
        import sqlite3
        from contextlib import closing

        key = 'scan_history_' + 'a' * 64
        token = 'b' * 32
        path = self.root / (key + '.' + token + '.sqlite3')
        items = [dict(name=f'Film {i}') for i in range(150)]
        with closing(sqlite3.connect(path)) as db:
            rows = movie_store.Rows(items)
            rows.db.backup(db)
            db.execute('PRAGMA user_version=1')
        config_store._sidecar_write(key + '.v1', [dict(id='old', gaps=dict(movieRowsV1=token, count=len(items)))])
        config_store.recover_scans()
        pinned = scan_history.get_by_id('old')['gaps']
        path = pinned.path
        before = path.read_bytes()
        movie_store.compress_existing(self.root, config_store._SIDECAR_LOCK)
        self.assertEqual(path.read_bytes(), before)
        del pinned
        with patch.object(movie_store.os, 'replace', side_effect=OSError('full')):
            movie_store.compress_existing(self.root, config_store._SIDECAR_LOCK)
        self.assertEqual(path.read_bytes(), before)
        movie_store.compress_existing(self.root, config_store._SIDECAR_LOCK)
        self.assertNotEqual(path.read_bytes(), before)
        self.assertEqual(list(scan_history.get_by_id('old')['gaps']), items)

    def test_compressed_history_positions_and_large_record(self):
        items = [dict(name=f'Film {i}', posterUrl=None) for i in range(515)]
        items[260]['name'] = 'é' * 310000
        config_store.put('scan_history', [dict(gaps=movie_store.Rows(items))])
        saved = config_store.get('scan_history')[0]['gaps']
        self.assertEqual(list(saved), items)
        positions = [515, 129, 128, 1, 260, 261, 262, 128]
        self.assertEqual(saved.page_by_position(positions), {i: items[i-1] for i in positions})
        self.assertTrue(saved.has_stored_posters())
        with self.assertRaises(OSError):
            saved.page_by_position([516])

    @expected_logs('app.services.config_store', 'Isolated malformed historical JSON for scan_history_*')
    def test_startup_quarantines_only_malformed_legacy_json(self):
        path = self.root / ('scan_history_' + 'a' * 64 + '.json')
        path.write_text('[{"gaps":[{}]}')
        config_store.recover_scans()
        self.assertEqual(next(self.root.glob('*.damaged')).read_text(), '[{"gaps":[{}]}')
        scan_history.record('movie', ['A'], 1, 1, gaps=movie_store.Rows([dict(tmdbId=8)]))
        self.assertEqual(len(scan_history.load()), 1)

    @expected_logs('app.services.config_store', 'Isolated damaged cache tmdb_collections.sqlite3')
    def test_damaged_cache_is_rebuildable_and_not_silently_deleted(self):
        path = self.root / 'tmdb_collections.sqlite3'
        path.write_bytes(b'Not a SQLite database')
        target = Path(config_store.cache_path(path.name))
        self.assertFalse(target.exists())
        self.assertEqual(next(target.parent.glob('*.damaged')).read_bytes(), b'Not a SQLite database')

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

    def test_single_library_deduplicates_editions_across_pages(self):
        first = dict(name='First', tmdbId=12, year=2020, overview='skip')
        other = dict(name='No ID', year=2001)
        movies = [first, other] + [dict(first, name='Later')] * 501 + [other, dict(tmdbId=9)]
        rows, ids = movie_store.merge({'Z': dict(movies=movies, tmdbIds=[12, 12, 9])}, ['Z', 'Z'])
        self.assertEqual(list(rows), [dict(name='First', tmdbId=12, year=2020, libraries=['Z']),
                                     dict(other, libraries=['Z']), dict(tmdbId=9, libraries=['Z'])])
        self.assertEqual(ids, {12, 9})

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
