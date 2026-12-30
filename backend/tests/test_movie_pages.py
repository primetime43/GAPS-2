import csv
import gc
import io
import sqlite3
import tempfile
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from flask import Flask

if __package__:
    from .expected_logs import expected_logs, expected_storage
else:
    from expected_logs import expected_logs, expected_storage

from app.blueprints.recommendations import recommendations_bp
from app.services import config_store, movie_pages, movie_store, scan_progress
from app.services.tmdb_service import TmdbGapScanResult, TmdbService


class MovieResultsTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(recommendations_bp)
        self.client = app.test_client()
        self.store = {}
        self.enterContext(patch.object(movie_pages.config_store, 'get', self.store.get))
        self.enterContext(patch.object(movie_pages.config_store, 'put', self.store.__setitem__))
        self.rows = [dict(tmdbId=i, name=f'Film {i:03}', collectionName='Saga', year='2010',
                          libraries=['A', 'B'] if i == 1 else ['A'], genreIds=[3],
                          owned=i == 103, voteAverage=i % 10, voteCount=i) for i in range(1, 104)]
        self.progress = dict(status='done', completed_at='now', libraries=['A'],
                             gaps=movie_store.Rows(self.rows))
        app.tmdb_service = SimpleNamespace(scan_progress=self.progress, last_completed_scan=self.progress)
        self.app = app
        self.addCleanup(movie_pages._indexes.clear)
        snapshot = self.client.get('/scan/progress?paged=true').get_json()
        self.assertEqual(snapshot['gaps'], [])
        self.q = dict(snapshotId=snapshot['snapshotId'], page=1, display='table', view='missing',
                      excluded=False, future=False, imdb=False, today='2026-12-29', year=2026,
                      unknown='Unknown', outside='Other', library='', search='', minRating=0,
                      minVotes=0, sort='default', ratingSource='tmdb')

    def request(self, **changes):
        return self.client.post('/results', json=dict(self.q, **changes))

    @patch('app.services.storage_errors.time.sleep')
    @expected_storage('movie_results', 'busy', sqlite=5)
    @expected_logs('app.services.storage_errors', 'operation=_read_results category=busy attempt=[1-3]/3 sqlite=5')
    def test_busy_retries_only_reads_never_exclusion_changes(self, sleep):
        busy = sqlite3.OperationalError('private')
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with patch.object(movie_pages, 'query', side_effect=busy) as query:
            for args, attempts in (({}, 3), ({'format': 'csv'}, 3), ({'action': 'apply', 'id': 42}, 1)):
                response = self.request(**args)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json['errorKey'], 'results.error.busy')
                self.assertEqual(query.call_count, attempts)
                query.reset_mock()
        self.assertEqual(sleep.call_count, 4)

    def test_history_reads_only_unchanged_rows_from_the_same_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            data = [dict(id='saved', gaps=movie_store.Rows(self.rows[:2]))]
            manifest = movie_store.publish(folder, 'scan_history', data, lambda *args: None)
            entry = movie_store.decode(folder, 'scan_history', manifest)[0]
            with patch.object(movie_pages.scan_history, 'get_by_id', return_value=entry):
                result = movie_pages.open_results(entry, 'saved', lambda batch: [
                    dict(batch[0], name='Enriched'), batch[1]])
                with patch.object(entry['gaps'], 'page_by_position',
                                  wraps=entry['gaps'].page_by_position) as read:
                    page = self.request(snapshotId=result['snapshotId']).json
                    read.assert_called_once_with([2])
                    self.assertEqual([g['name'] for g in page['groups'][0]['gaps']],
                                     ['Enriched', 'Film 002'])
                entry['gaps'] = movie_store.Rows(self.rows[:2])
                self.assertEqual(self.request(snapshotId=result['snapshotId']).status_code, 409)

    def test_windows_and_exports(self):
        self.assertEqual(len(self.client.get('/scan/progress').json['gaps']), 103)
        for sort in ('default', 'name', 'votes', 'year', 'rating', 'missingCount'):
            for display, n in [('cards', 60), ('table', 50)]:
                page = self.request(sort=sort, display=display).json
                self.assertEqual(page['ownedCount'], 1)
                self.assertEqual(page['groups'][0]['total'], 102)
                self.assertEqual(len(page['groups'][0]['gaps']), n)
        self.assertEqual(self.request(sort='votes').json['groups'][0]['gaps'][0]['tmdbId'], 102)
        self.assertEqual(self.request(page=99).json['page'], 3)
        with self.request(format='csv', page=2) as res:
            self.assertEqual(len(list(csv.reader(io.StringIO(res.data.decode('utf-8-sig'))))), 103)
        with self.request(format='xlsx') as res:
            with ZipFile(io.BytesIO(res.data)) as archive:
                self.assertIsNone(archive.testzip())

    def test_filtered_group_shared_and_stale(self):
        q = dict(group='Saga', search='film 0', library='A')
        preview = self.request(action='preview', **q).json
        self.assertEqual((preview['count'], preview['shared']), (99, ['A', 'B']))
        q.update(action='apply', signature=preview['signature'])
        self.assertEqual(self.request(**q).status_code, 200)
        self.assertEqual(self.request(**q).status_code, 409)
        self.assertEqual(self.request().json['missingCount'], 3)
        self.store['ignored_movies'].append(400)
        self.assertEqual(self.request(excluded=True, genre=3).json['exclusionCount'], 100)
        self.assertEqual(self.request(excluded=True, library='B').json['exclusionCount'], 1)
        self.assertEqual(self.request(excluded=True, search='TMDB #').json['resultEntryCount'], 1)
        self.progress['completed_at'] = 'later'
        self.assertEqual(self.request().status_code, 409)

    def test_filters_scope_and_imdb(self):
        self.assertEqual(self.request(minRating=1).json['ratingHiddenCount'], 10)
        self.assertEqual(self.request(search='SAGA', genre=4).json['missingCount'], 0)
        self.assertEqual(self.request(search='%').json['resultEntryCount'], 0)
        self.app.tmdb_service.get_imdb_ids = lambda ids: list(map(str, ids))
        self.app.imdb_service = SimpleNamespace(get_ratings=lambda ids: {'1': dict(aggregateRating=0, voteCount=9)})
        self.assertEqual(self.request(imdb=True, ratingSource='imdb', minRating=1).json['missingCount'], 101)
        self.assertEqual(self.request(sort='invalid').status_code, 400)
        token = movie_pages.scan_scope.set('other')
        try:
            self.assertEqual(self.request().status_code, 409)
        finally:
            movie_pages.scan_scope.reset(token)

    def test_repeated_recommendations_and_missing_metadata(self):
        rows = [dict(self.rows[0], libraries=['A'], collectionName='Z', name='Charlie'),
                dict(self.rows[1], libraries=['A'], collectionName='A', name='Bravo'),
                dict(self.rows[0], libraries=['B'], collectionName='Z', name='Alpha', year='',
                     voteAverage=None)]
        self.progress.update(gaps=movie_store.Rows(rows), completed_at='updated')
        self.q.update(snapshotId=self.client.get('/scan/progress?paged=true').json['snapshotId'])
        self.assertEqual(self.request().json['missingCount'], 2)
        table = self.request(sort='name', future=True).json
        self.assertEqual([g['name'] for g in table['groups']], ['Z', 'A', 'Z'])
        cards = self.request(sort='name', future=True, display='cards').json
        self.assertEqual([g['name'] for g in cards['groups'][0]['gaps']], ['Alpha', 'Charlie'])
        preview = self.request(id=1, action='preview', library='A').json
        self.assertEqual(preview['shared'], ['A', 'B'])
        self.assertEqual(self.request(id=1, action='apply', library='A', signature=preview['signature']).status_code, 200)
        result = self.request(excluded=True).json
        self.assertEqual((result['exclusionCount'], result['resultEntryCount']), (1, 2))
        preview = self.request(group='Z', excluded=True, action='preview').json
        self.assertEqual(preview['count'], 1)
        self.assertEqual(self.request(group='Z', excluded=True, action='apply',
                                      signature=preview['signature']).status_code, 200)
        self.assertEqual(self.store['ignored_movies'], [])

    def test_only_visible_originals_are_decoded_and_export_keeps_year_text(self):
        rows = self.progress['gaps']
        with patch.object(rows, 'page_by_position', wraps=rows.page_by_position) as fetch:
            data = self.request(page=3).json
            fetch.assert_called_once_with([101, 102])
            self.assertEqual([g['tmdbId'] for g in data['groups'][0]['gaps']], [101, 102])
            with self.request(format='csv') as response:
                self.assertEqual(len(response.data.decode('utf-8-sig').splitlines()), 103)
            self.assertEqual(fetch.call_count, 1)
        index = next(iter(movie_pages._indexes.values()))
        self.assertEqual(index.db.execute('SELECT count(payload) FROM movies').fetchone()[0], 0)
        data = movie_pages.open_results(dict(gaps=[dict(self.rows[0], year='0007')]), single=True)
        with self.request(snapshotId=data['snapshotId'], format='csv') as response:
            self.assertIn(b',0007,1,No', response.data)

    def test_persisted_window_and_hydrated_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'published.sqlite3'
            rows = self.progress['gaps']
            rows.db.execute('PRAGMA user_version=1')
            rows.db.execute('VACUUM INTO ?', (str(path),))
            stored = movie_store._open(path, len(rows))
            self.progress.update(gaps=stored)
            opened = movie_pages.open_results(self.progress)
            self.assertEqual(self.request(snapshotId=opened['snapshotId'], sort='votes')
                             .json['groups'][0]['gaps'][0]['tmdbId'], 102)
            with self.assertRaises(OSError):
                stored.page_by_position([1, 200])
            with patch.object(movie_pages.scan_history, 'get_by_id', return_value={'id': 'saved'}):
                saved = movie_pages.open_results(dict(gaps=stored), history='saved',
                                                 hydrate=lambda batch: [dict(g, posterUrl='test') for g in batch])
                self.assertEqual(self.request(snapshotId=saved['snapshotId'])
                                 .json['groups'][0]['gaps'][0]['posterUrl'], 'test')

    def test_filtered_stack_order_survives_search_and_scope_changes(self):
        rows = [dict(self.rows[0], name='Hidden', collectionName='Z', libraries=['A']),
                dict(self.rows[1], name='Été %', collectionName='A', libraries=['B']),
                dict(self.rows[2], name='Été %', collectionName='Z', libraries=['B'])]
        self.progress.update(gaps=movie_store.Rows(rows), completed_at='new')
        self.q.update(snapshotId=movie_pages.open_results(self.progress)['snapshotId'], display='cards')

        def groups(**changes):
            return [g['name'] for g in self.request(**changes).json['groups']]

        self.assertEqual(groups(), ['Z', 'A'])
        self.assertEqual(groups(search='ÉTÉ %'), ['Z', 'A'])
        self.assertEqual(groups(search='été', library='B'), ['A', 'Z'])
        self.assertEqual(groups(search='été'), ['Z', 'A'])
        self.store['ignored_movies'] = [1, 999]
        self.assertEqual(groups(search='été'), ['A', 'Z'])
        self.assertEqual(groups(search='HORS', excluded=True, outside='Hors sélection'), ['Hors sélection'])
        self.assertEqual(groups(search='hors', excluded=True, outside='Other'), [])


class PublishedRowsTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config_store, '_DATA_DIR', folder))
        self.enterContext(patch.object(config_store, 'load', return_value={}))
        self.addCleanup(movie_pages._indexes.clear)
        self.tracker = scan_progress.ScanProgressTracker(extra_fields={}, seed_key='last_scan')

    def finish(self, stamp):
        token = self.tracker.begin(total=2, total_owned=2, libraries=['Films'])
        rows = movie_store.Rows(dict(tmdbId=i, name=stamp, year='2000') for i in (1, 2))
        self.assertTrue(self.tracker.finish(token, gaps=rows, total_owned=2, completed_at=stamp))
        return self.tracker.snapshot

    def test_manual_history_precedes_visibility_and_releases_workspace(self):
        service = TmdbService.__new__(TmdbService)
        service._scan = self.tracker
        token = self.tracker.begin(total=0, total_owned=0, libraries=['Films'])
        result = TmdbGapScanResult(gaps=movie_store.Rows([{'tmdbId': 7}]))
        original = weakref.ref(result.gaps)
        service.find_collection_gaps = lambda *a, **kw: result
        seen = []

        def compact(**entry):
            seen.append((self.tracker.snapshot['status'], list(entry['gaps'])))

        with patch('app.services.tmdb_service.scan_history.record', new=compact):
            service._run_scan('fake', [], set(), False, ['Films'], token)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], 'scanning')
        self.assertIsNone(original())
        self.assertIs(result.gaps, self.tracker.snapshot['gaps'])
        self.assertIsNotNone(result.gaps.path)
        self.assertEqual(list(seen[0][1]), [{'tmdbId': 7}])

    def test_published_rows_replace_workspace_without_invalidating_open_page(self):
        snapshot = self.finish('a')
        original = weakref.ref(snapshot['gaps'])
        reader = iter(snapshot['gaps'])
        self.assertEqual(next(reader)['tmdbId'], 1)
        opened = movie_pages.open_results(snapshot)
        scan_progress.persist_gap_scan('last_scan', snapshot, '', tracker=self.tracker)
        published = self.tracker.snapshot
        self.assertTrue(published['gaps'].path.is_file())
        self.assertIs(published['gaps'], self.tracker.completed_snapshot['gaps'])
        self.assertEqual(movie_pages.open_results(published)['snapshotId'], opened['snapshotId'])
        self.assertEqual(next(reader)['tmdbId'], 2)
        del reader, snapshot
        gc.collect()
        self.assertIsNone(original())
        self.assertEqual(published['gaps'].page_by_position([2])[2]['name'], 'a')
        movie_pages.open_results(self.finish('b'))
        self.assertNotIn(opened['snapshotId'], [i.token for i in movie_pages._indexes.values()])

    def test_delayed_publication_keeps_new_scan_and_cancel_state(self):
        snapshot = self.finish('a')
        self.tracker.begin(total=4, total_owned=3, libraries=['Other'])
        scan_progress.persist_gap_scan('last_scan', snapshot, '', tracker=self.tracker)
        self.assertEqual(self.tracker.snapshot['status'], 'scanning')
        self.assertTrue(self.tracker.cancel())
        self.assertEqual(self.tracker.snapshot['status'], 'cancelled')
        self.assertTrue(self.tracker.completed_snapshot['gaps'].path.is_file())
        newer = self.finish('c')
        scan_progress.persist_gap_scan('last_scan', snapshot, '', tracker=self.tracker)
        self.assertIs(self.tracker.snapshot['gaps'], newer['gaps'])

    @expected_logs('app.services.scan_progress', 'Failed to persist last_scan: full')
    def test_failed_manifest_and_partial_publication(self):
        verified = self.finish('a')
        scan_progress.persist_gap_scan('last_scan', verified, '', tracker=self.tracker)
        snapshot = self.finish('b')
        with patch.object(config_store.Catalog, 'write', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                scan_progress.persist_gap_scan('last_scan', snapshot, '', tracker=self.tracker)
        self.assertIs(self.tracker.snapshot['gaps'], snapshot['gaps'])
        self.assertEqual(config_store.get('last_scan')['completed_at'], 'a')
        scan_progress.persist_gap_scan('last_scan', snapshot, 'partial', tracker=self.tracker)
        saved = config_store.get('last_scan')
        self.assertEqual(next(iter(saved['last_verified']['gaps']))['name'], 'a')
        self.assertEqual(next(iter(self.tracker.snapshot['gaps']))['name'], 'b')
