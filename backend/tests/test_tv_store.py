import gc
import json
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from flask import Flask

from app.blueprints.scan_response import scan_response
from app.services import config_store, movie_store, scan_history, tv_store
from app.services.media_servers import collect_tv_inventory, scan_scope
from app.services.movie_cache import MovieCache
from app.services.tmdb_service import TmdbService
from app.services.tvdb_service import TvdbService


class SeriesStorageTests(TestCase):
    def test_batch_ownership_by_id_and_title_preserves_duplicate_recommendations(self):
        owned = movie_store.IdSet([1])
        titles = movie_store.IdSet(['episode 2|2000'])
        page = Future()
        page.set_result([dict(tmdbId=i, name=f'Episode {i}', releaseDate='2000-01-02')
                         for i in range(1, 505)])
        ready = [(dict(name=name, libraries=[name]), page) for name in ('A', 'B')]
        for show_existing in (False, True):
            db = movie_store.workspace()
            self.addCleanup(db.close)
            results = tv_store.Results(db)
            with patch.object(movie_store.IdSet, '__contains__', side_effect=AssertionError):
                TmdbService._store_recommendations(results, ready, owned, titles, show_existing)
            rows = list(results.ordered())
            expected = range(1 if show_existing else 3, 505)
            self.assertEqual([(r['libraries'], r['tmdbId'], r['owned']) for r in rows],
                             [([name], i, i <= 2) for name in ('A', 'B') for i in expected])
        self.assertNotIn('owned', page.result()[0])

    def test_batch_refresh_replaces_only_requested_parts_and_preserves_order(self):
        cache = MovieCache(self.root / 'movies.sqlite3', 'fr', 60)
        data = {i: dict(name=str(i), parts=[dict(id=i), dict(id=1000+i)]) for i in range(130)}
        cache.save({}, data, {}, {})
        cache.save({}, {i: dict(parts=[dict(id=2000+i)]) for i in range(129)}, {}, {})
        for i in range(129):
            self.assertEqual(cache.collection(i)['parts'], [dict(id=2000+i)])
        self.assertEqual(cache.collection(129), data[129])
        self.assertEqual(cache.parts([0, 1000, 129]), {129: dict(id=129)})

    def test_cache_owners_release_sqlite_handles_on_teardown(self):
        movies = MovieCache(self.root / 'movies.sqlite3', 'fr', 60)
        tv = TvdbService('http://lab.invalid')
        handles = movies.db, tv._disk
        tv._session.close()
        del movies, tv
        gc.collect()
        for db in handles:
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder, _cache={},
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _KEY_FILE=str(self.root / '.config.key'), _fernet=None))
        token = scan_scope.set('a' * 64)
        self.addCleanup(scan_scope.reset, token)

    def tvdb(self):
        service = TvdbService('http://lab.invalid')
        self.addCleanup(service._session.close)
        self.addCleanup(service._disk.close)
        return service

    def test_inventory_projects_seeds_and_preserves_full_browse_rows(self):
        inventory = tv_store.Inventory()
        show = dict(serverId='01', name='Été', year=2000, tmdbId=12, tvdbId=None,
                    imdbId='tt01', overview='long' * 1000, posterUrl='/poster')
        edition = dict(show, serverId='02', tvdbId=17)
        inventory.add([show, edition])
        library = inventory.result()
        self.assertEqual(list(library['shows']), [show, edition])
        self.assertEqual(list(library['tmdbIds']), [12, 12])
        self.assertEqual(list(library['tvdbIds']), [17])
        rows, ids = collect_tv_inventory({'A': library, 'B': library}, ['B', 'A'], 'tmdb')
        self.assertEqual(ids, {12})
        self.assertEqual(list(rows), [dict(name='Été', year=2000, tmdbId=12, tvdbId=None,
                                           libraries=['B', 'A'])])

    def test_stream_keeps_original_generation_across_publish_and_request_teardown(self):
        app = Flask(__name__)
        key = 'last_tv_scan_tmdb'
        data = [dict(name='Été "雪"', tmdbId=i) for i in range(1001)]
        config_store.put(key, dict(gaps=movie_store.Rows(data)))
        with app.test_request_context():
            snapshot = config_store.get(key)
            response = scan_response(snapshot)
            self.assertIn('gaps', snapshot)
            del snapshot
        with response:
            self.assertTrue(response.is_streamed)
            chunks = iter(response.response)
            prefix = next(chunks)
            config_store.put(key, dict(gaps=movie_store.Rows([])))
            self.assertEqual(json.loads(prefix + b''.join(chunks)), dict(gaps=data))
        with app.test_request_context():
            self.assertEqual(scan_response(config_store.get(key)).json, dict(gaps=[]))

    def test_disconnected_client_does_not_read_remaining_batches(self):
        read = []

        class Watched(movie_store.Rows):
            def __iter__(self):
                for i in range(1001):
                    read.append(i)
                    yield dict(id=i)

        with Flask(__name__).test_request_context():
            with scan_response(dict(status='done', gaps=Watched())) as response:
                chunks = iter(response.response)
                next(chunks)
                next(chunks)
        self.assertEqual(len(read), movie_store.BATCH)

    def test_inventory_preserves_missing_ids_and_provider_specific_provenance(self):
        data = dict(shows=[dict(name='X', year=2000, tvdbId=4), dict(name='Y', tmdbId=8)],
                    tvdbIds=[4], tmdbIds=[8])
        for provider, expected in [('tmdb', 8), ('tvdb', 4)]:
            for include in (True, False):
                rows, ids = collect_tv_inventory({'A': data, 'B': data}, ['B', 'A', 'B'], provider,
                                                 include_unidentified=include)
                self.assertEqual(len(rows), 2 if include else 1)
                self.assertEqual(ids, {expected})
                self.assertTrue(all(row['libraries'] == ['B', 'A'] for row in rows))

    def test_cache_restart_language_expiration_and_stale_request(self):
        path = self.root / 'tvdb_cache.json'
        meta = dict(name='Legacy', firstAired='2000-01-01', lists=[])
        path.write_text(json.dumps(dict(series={'5': dict(value=meta, at=time.time()),
                                                '6': dict(value=meta, at=1)})))
        service = self.tvdb()
        self.assertEqual(service._cached('series', 5), meta)
        self.assertIsNone(service._cached('series', 6))
        other = self.tvdb()
        self.assertEqual(other._get_series_extended(5), meta)
        previous = other._epoch
        with patch.object(other, '_preferred_language', return_value='fra'):
            other.reload_preferences()
        other._remember('series', 6, meta, previous)
        self.assertIsNone(other._cached('series', 5))
        self.assertIsNone(other._cached('series', 6))

    def test_large_list_keeps_order_after_restart_and_concurrent_clear(self):
        service = self.tvdb()
        members = [dict(seriesId=i) for i in range(1101, 0, -1)]
        with patch.object(service, '_extended_data', return_value=dict(entities=members + members)):
            first = service._get_list_members(12)['series']
        self.assertEqual(list(first), list(range(1101, 0, -1)))
        other = self.tvdb()
        with patch.object(other, '_extended_data', side_effect=AssertionError):
            cached = other._get_list_members(12)['series']
        self.assertIsInstance(cached, movie_store.Rows)
        other.clear_cache()
        self.assertEqual(list(cached), list(first))

    def test_progress_files_are_scoped_and_legacy_snapshot_survives_failed_publish(self):
        for provider in ('tmdb', 'tvdb'):
            key = 'last_tv_scan_' + provider
            legacy = dict(provider=provider, gaps=[dict(name='old')])
            config_store.put(key, legacy)
            new = dict(provider=provider, gaps=movie_store.Rows([dict(name='new')]))
            with patch.object(config_store.Catalog, 'write', side_effect=OSError('full')):
                with self.assertRaises(OSError):
                    config_store.put(key, new)
            self.assertEqual(config_store.get(key), legacy)
            config_store.put(key, new)
        for provider in ('tmdb', 'tvdb'):
            key = 'last_tv_scan_' + provider
            self.assertEqual(config_store.get(key)['provider'], provider)
            token = scan_scope.set('b' * 64)
            try:
                self.assertIsNone(config_store.get(key))
            finally:
                scan_scope.reset(token)

    def test_cancel_stops_submission_at_one_batch(self):
        submitted = []
        active = threading.Event()
        active.set()

        def items():
            for i in range(5000):
                submitted.append(i)
                yield i

        with ThreadPoolExecutor(2) as pool:
            for _ in tv_store.completed(pool, lambda n: n, items(), active.is_set):
                active.clear()
        self.assertEqual(len(submitted), 64)

    def test_tmdb_ownership_by_title_and_id_and_compact_history(self):
        service = TmdbService('http://lab.invalid', 'image')
        self.addCleanup(service._session.close)
        self.addCleanup(service._movie_db.db.close)
        seeds = [dict(tmdbId=1, name='Seed'), dict(name='Été', year=2000)]
        entries = [dict(id=i, name=title, first_air_date='2000-01-01')
                   for i, title in [(2, 'ÉTÉ'), (3, 'owned'), (4, 'new')]]
        with patch.object(service, '_request_scan_metadata', return_value=dict(results=entries)):
            result = service.find_tv_recommendation_gaps(seeds, movie_store.IdSet([3]), True)
        self.assertEqual([(g['tmdbId'], g['owned']) for g in result.gaps], [(2, True), (3, True), (4, False)])
        scan_history.record('tv', ['TV'], 2, 0, provider='tmdb', gaps=result.gaps)
        entry = scan_history.latest('tv')
        self.assertEqual(entry['missing'], 1)
        self.assertEqual(scan_history.get_by_id(entry['id'])['gaps'][0]['tmdbId'], 4)

    def test_series_can_cross_one_thousand_full_pages(self):
        from types import SimpleNamespace
        from app.services.emby_service import EmbyService
        from app.services.jellyfin_service import JellyfinService

        total = 1000 * movie_store.BATCH + 1
        connection = SimpleNamespace(items_url='mock', api_key='fake')

        def get(url, *, params, **kwargs):
            start = int(params['StartIndex'])
            self.assertEqual(int(params['Limit']), movie_store.BATCH)
            items = list(range(start, min(start + movie_store.BATCH, total)))
            return SimpleNamespace(status_code=200, json=lambda: dict(Items=items, TotalRecordCount=total))

        for service in (JellyfinService(), EmbyService()):
            sizes = []
            with patch('requests.get', get):
                _, status = service._fetch_all_items(connection, {'IncludeItemTypes': 'Series'}, 30,
                                                     page_sink=lambda page: sizes.append(len(page)))
            self.assertIsNone(status)
            self.assertEqual(sizes, [movie_store.BATCH] * 1000 + [1])
