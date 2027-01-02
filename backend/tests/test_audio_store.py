import json
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import requests
from flask import Flask

if __package__:
    from .expected_logs import expected_logs, expected_storage
else:
    from expected_logs import expected_logs, expected_storage

from app.blueprints.audio_analysis import _snapshot_response, audio_analysis_bp
from app.services import audio_store, config_store
from app.services.audio_analysis import AudioAnalysisError, AudioAnalysisService, PROFILES_KEY, result_key
from app.services.emby_service import EmbyService
from app.services.jellyfin_service import JellyfinService
from app.services.media_servers import server_scope


class MovieSnapshotTests(TestCase):
    def test_seven_concurrent_profiles_reclaim_old_runs_across_ten_publications(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = lambda key: str(root / f'{key}.sqlite3')
        self.enterContext(patch.object(audio_store, '_path', side_effect=path))
        self.enterContext(patch.object(audio_store, '_legacy_path', return_value=path('legacy')))
        barrier = Barrier(7, timeout=30)

        def publish(profile):
            for cycle in range(10):
                with audio_store.build('scope', profile) as snap:
                    barrier.wait()
                    movie = dict(id=profile, title=str(cycle), collections=[])
                    snap.append([(movie, json.dumps(movie))])
                    snap.finish(dict(settings=dict(kind='movie')))
                audio_store.purge('scope', profile, snap.run)
                saved = dict(id=profile, scope='scope', snapshot=snap.run)
                with audio_store.read(saved) as (_, rows):
                    self.assertEqual(list(rows), [movie])
                with audio_store._connect(profile) as db:
                    self.assertEqual(list(db.execute('SELECT run FROM audio_runs')), [(snap.run,)])
                    self.assertEqual(db.execute('SELECT count(*) FROM audio_fields').fetchone(), (1,))
                    self.assertEqual(list(db.execute('PRAGMA foreign_key_check')), [])

        with ThreadPoolExecutor(max_workers=7) as pool:
            list(pool.map(publish, [f'profile-{i}' for i in range(7)]))

    def test_collection_batch_rolls_back_links_and_never_completes_partial_group(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(audio_store._SCHEMA)
        db.execute("INSERT INTO audio_runs VALUES ('run','scope','profile',NULL)")
        snapshot = audio_store.Snapshot(db, 'run')
        snapshot.append([(dict(id=str(i), title='T'), '{}') for i in range(500)])
        snapshot.add_groups(0, [dict(id=str(i), name='Set') for i in range(2)])
        with self.assertRaises(sqlite3.IntegrityError):
            snapshot.write_collections([(str(i), 0) for i in range(500)] + [('0', 0)], [0])
        self.assertEqual(db.execute('SELECT count(*) FROM audio_members').fetchone()[0], 0)
        snapshot.write_collections([('0', 0), ('1', 1)], [1])
        self.assertEqual(list(db.execute('SELECT complete FROM audio_groups ORDER BY position')), [(0,), (1,)])

    def test_retiring_legacy_fields_keeps_compact_generation(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(audio_store._SCHEMA)
        for run in ('old', 'new'):
            db.execute("INSERT INTO audio_runs VALUES (?,'scope','profile',NULL)", (run,))
            snap = audio_store.Snapshot(db, run)
            snap.append([(dict(id='same', title=run), '{}')])
            if run == 'old':
                db.execute("UPDATE audio_fields SET run='old'")
                db.execute('DELETE FROM audio_field_runs')
        self.assertEqual(audio_store._field_key(db, 'old'), 'old')
        self.assertIsInstance(snap.field_key, int)
        audio_store._discard(db, ('old',))
        self.assertEqual(db.execute('SELECT run FROM audio_fields').fetchall(), [(snap.field_key,)])
        audio_store._discard(db, ('new',))
        for table in ('audio_fields', 'audio_field_runs'):
            self.assertIsNone(db.execute(f'SELECT 1 FROM {table}').fetchone())

    def test_field_batches_keep_positions_and_rollback_on_duplicate(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(audio_store._SCHEMA)
        db.execute("INSERT INTO audio_runs VALUES ('run','scope','profile',NULL)")
        snapshot = audio_store.Snapshot(db, 'run')
        statements = []
        db.set_trace_callback(statements.append)
        rows = [(dict(id=str(i), title='T', year=i), '{}') for i in range(101)]
        snapshot.append(rows)
        self.assertEqual(sum(sql.startswith('INSERT INTO audio_fields') for sql in statements), 3)
        self.assertEqual(db.execute('SELECT position, year FROM audio_fields ORDER BY position').fetchall(),
                         [(i, i) for i in range(101)])
        with self.assertRaises(sqlite3.IntegrityError):
            snapshot.append([(dict(id='new', title='T'), '{}'), rows[0]])
        self.assertEqual(snapshot.count, 101)
        self.assertEqual(db.execute('SELECT count(*) FROM audio_movies').fetchone()[0], 101)

    def test_snapshot_closes_spool_on_completion_abort_and_unstarted_response(self):
        with Flask(__name__).test_request_context('/'):
            for mode in ('complete', 'abort', 'unstarted'):
                with self.subTest(mode=mode), tempfile.SpooledTemporaryFile(max_size=1) as body:
                    with patch('app.blueprints.audio_analysis.SpooledTemporaryFile', return_value=body):
                        response = _snapshot_response({'result': {}}, iter([{'id': 'x' * 70000}]))
                    if mode == 'complete':
                        self.assertEqual(len(response.get_json()['result']['rows'][0]['id']), 70000)
                        self.assertTrue(body.closed)
                    elif mode == 'abort':
                        self.assertTrue(next(response.response))
                    response.close()
                    self.assertTrue(body.closed)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.multiple(config_store, _DATA_DIR=folder.name, _cache={},
                                         _CONFIG_FILE=str(self.root / 'config.enc'),
                                         _KEY_FILE=str(self.root / '.config.key'), _fernet=None))
        self.app = Flask(__name__)
        self.app.register_blueprint(audio_analysis_bp, url_prefix='/api/audio-analysis')
        self.app.schedule_service = Mock()
        self.service = self.app.audio_analysis_service = AudioAnalysisService(self.app)
        self.client = self.app.test_client()
        self.media = self.app.jellyfin_service = JellyfinService()
        self.libs = [dict(id=str(i), title=name, type='movie') for i, name in enumerate(('Films', 'Anime'))]
        self.media._api_key = 'fiction-private-key'
        self.media._server_url = 'http://lab.invalid'
        self.active = self.media._active_server = dict(server='Fixture', serverUrl=self.media._server_url,
                                                       libraries=self.libs)
        self.media.fetch_libraries = lambda **kw: (self.libs, None)
        self.scope = server_scope('jellyfin', self.active, self.media)
        self.settings = dict(name='Audio', libraries=['Films'], kind='movie', required=['en'], preferred='fr')
        self.pid = self.service.save('jellyfin', self.active, self.settings)['id']
        self.path = '/api/audio-analysis/' + self.pid
        self.url = self.path + '?source=jellyfin'
        self.db = Path(audio_store._path(self.pid))
        self.movies = [dict(Id='a', Name='Été "A"', MediaSources=[
            dict(MediaStreams=[dict(Type='Audio', Language=x)]) for x in ('eng', 'fre')]),
            dict(Id='b', Name='B'), dict(Id='virtual', LocationType='Virtual'), {}]
        self.boxes = [dict(Id='c', Name='Saga'), dict(Id='d', Name='Saga', ImageTags={'Primary': 'cover'})]
        self.pages = {'0': self.movies, '1': [], None: self.boxes, 'c': [dict(Id='a'), dict(Id='outside')],
                      'd': [dict(Id='a'), dict(Id='b')]}
        self.enterContext(patch.object(requests, 'get', self.fetch))

    def fetch(self, url, *, params, **kwargs):
        self.assertEqual(url, 'http://lab.invalid/Items')
        self.assertFalse(kwargs['allow_redirects'])
        data = self.pages[params.get('ParentId')]
        start = int(params['StartIndex'])
        if callable(data):
            return data(start)
        return self.page(data[start:start+int(params['Limit'])], len(data))

    @staticmethod
    def page(items, total, status=200):
        return SimpleNamespace(status_code=status, json=lambda: dict(Items=items, TotalRecordCount=total))

    def scan(self):
        self.service.start('jellyfin', self.active, self.pid, scheduled=True)
        return self.client.get(self.url).json

    def profile(self):
        return config_store.get(PROFILES_KEY)[self.pid]

    def test_pollers_wait_for_cleanup_without_blocking_other_profiles(self):
        previous = self.scan()['lastRun']
        other = self.service.save('jellyfin', self.active, dict(self.settings, name='Other'))['id']
        entered, release = Event(), Event()
        purge = audio_store.purge

        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            purge(*args, **kwargs)

        with patch.object(audio_store, 'purge', delayed), ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.service.start, 'jellyfin', self.active, self.pid, scheduled=True)
            try:
                self.assertTrue(entered.wait(5))
                summary = self.client.get(self.url + '&summary=true').json
                self.assertEqual(summary['lastRun'], previous)
                self.assertIsNotNone(summary['progress'])
                self.assertNotIn('previousRun', summary['progress'])
                self.assertIsNone(self.service.status(self.scope, other, summary=True)['progress'])
                with self.assertRaises(AudioAnalysisError):
                    self.service.start('jellyfin', self.active, self.pid)
                self.service.cancel(self.scope, self.pid)
            finally:
                release.set()
            worker.result(timeout=5)
        final = self.client.get(self.url + '&summary=true').json
        self.assertIsNone(final['progress'])
        self.assertNotEqual(final['lastRun'], previous)
        self.assertEqual(final['lastRun']['status'], 'completed')

    def test_large_cleanup_and_duplicate_membership_rollback(self):
        with audio_store.build(self.scope, self.pid) as old:
            old.append([({'id': str(i), 'title': 'a'}, '{}') for i in range(2101)])
            old.add_groups(0, [{'id': 'group', 'name': 'Set'}])
            with self.assertRaises(sqlite3.IntegrityError):
                old.add_members(0, [{'Id': str(i)} for i in range(501)] + [{'Id': '0'}])
            self.assertEqual(old.db.execute('SELECT count(*) FROM audio_members').fetchone()[0], 0)
            old.add_members(0, [{'Id': str(i)} for i in range(2101)])
            self.assertEqual(old.db.execute('SELECT count(*) FROM audio_members').fetchone()[0], 2101)
        with audio_store.build(self.scope, self.pid) as current:
            current.append([({'id': '0', 'title': 'keep'}, '{}')])
        audio_store.purge(self.scope, self.pid, keep=current.run)
        with audio_store._connect(self.pid) as db:
            self.assertEqual(db.execute('SELECT run,title FROM audio_movies').fetchall(), [(current.run, 'keep')])
            self.assertEqual(db.execute('SELECT run FROM audio_runs').fetchall(), [(current.run,)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_roundtrip_order_labels_and_exclusion_without_full_read(self):
        state = self.scan()
        self.assertEqual(state['lastRun']['status'], 'completed')
        self.assertNotIn('snapshot', state['profile'])
        self.assertEqual(state, self.service.status(self.scope, self.pid))
        a, b = state['result']['rows']
        self.assertEqual([a['title'], b['title']], ['Été "A"', 'B'])
        self.assertEqual([g['id'] for g in a['collections']], ['c', 'd'])
        self.assertEqual(a['languages'], ['en', 'fr'])
        self.assertEqual(len(a['versions']), 2)
        self.assertIn('itemId=d', b['collections'][0]['posterUrl'])
        self.assertNotIn(self.media._api_key.encode(), self.db.read_bytes())
        self.assertFalse((self.root / (result_key(self.pid) + '.json')).exists())
        with patch.object(audio_store, 'read', side_effect=AssertionError):
            self.assertNotIn('result', self.client.get(self.url + '&summary=true').json)
            for key, label in [('item/a', a['title']), ('collection/d', 'Saga')]:
                response = self.client.put(self.path + '/exclusions?source=jellyfin',
                                           json=dict(key=key, excluded=True))
                self.assertEqual(response.json[key], label)
            with self.assertRaisesRegex(AudioAnalysisError, 'no longer'):
                self.service.exclude(self.scope, self.pid, dict(key='item/outside', excluded=True))
        self.app.audio_analysis_service = AudioAnalysisService(self.app)
        self.assertEqual(self.client.get(self.url).json['result'], state['result'])
        self.media._api_key = 'second-account'
        self.assertEqual(self.client.get(self.url).json['errorKey'], 'audio.error.notFound')
        with self.assertRaises(sqlite3.DatabaseError), audio_store.read(dict(self.profile(), scope='other')):
            pass

    @expected_storage('audio.inventory', 'jellyfin')
    def test_more_than_1000_pages_then_repeated_page_preserves_results(self):
        self.pages['0'] = lambda start: self.page([dict(Id=str(start))], 1001)
        result = self.scan()['result']
        self.assertEqual(len(result['rows']), 1001)
        self.pages['0'] = lambda start: self.page([dict(Id=str(start % 2))], 1001)
        state = self.scan()
        self.assertEqual(state['lastRun']['status'], 'failed')
        self.assertEqual(state['result'], result)

    def test_slow_download_keeps_original_after_next_scan(self):
        self.pages['0'] = [dict(Id=str(i), Name='x' * 1500) for i in range(900)]
        self.service.start('jellyfin', self.active, self.pid, scheduled=True)
        with self.client.get(self.url, buffered=False) as response:
            self.pages['0'] = self.movies
            self.assertEqual(len(self.scan()['result']['rows']), 2)
            self.assertEqual(len(response.json['result']['rows']), 900)
            self.assertEqual(response.content_length, len(response.data))

    def test_short_pages_and_multi_batch_http(self):
        starts = []

        def page(start):
            starts.append(start)
            return self.page([dict(Id=str(i)) for i in range(start, min(start+250, 501))], 501)

        self.pages['0'] = page
        result = self.scan()['result']
        self.assertEqual(starts, [0, 250, 500])
        self.assertEqual([x['id'] for x in result['rows']], list(map(str, range(501))))
        self.pages['0'] = []
        self.assertEqual(self.scan()['result']['rows'], [])

    def test_partial_collections_never_publish_half_a_group(self):
        self.pages['c'] = lambda start: self.page([dict(Id='a')], 2) if not start else self.page([], 2, 503)
        result = self.scan()['result']
        self.assertTrue(result['collectionWarning'])
        self.assertEqual([g['id'] for g in result['rows'][0]['collections']], ['d'])
        self.pages[None] = lambda start: self.page([], 0, 401)
        result = self.scan()['result']
        self.assertTrue(result['collectionWarning'])
        self.assertEqual([x['collections'] for x in result['rows']], [[], []])

    def test_cancel_during_fetch_keeps_previous_generation_and_allows_reader(self):
        previous = self.scan()['result']
        arrived, release = Event(), Event()

        def page(start):
            if not start:
                return self.page([dict(Id='new')], 2)
            arrived.set()
            release.wait(5)
            return self.page([dict(Id='last')], 2)

        self.pages['0'] = page
        thread = Thread(target=self.service.start, args=('jellyfin', self.active, self.pid),
                        kwargs={'scheduled': True})
        thread.start()
        try:
            self.assertTrue(arrived.wait(5))
            with audio_store._connect(self.pid) as db:
                db.execute('BEGIN IMMEDIATE')
                db.rollback()
            self.assertEqual(self.client.get(self.url).json['result'], previous)
            self.service.cancel(self.scope, self.pid)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        state = self.client.get(self.url).json
        self.assertEqual(state['lastRun']['status'], 'cancelled')
        self.assertEqual(state['result'], previous)

    @expected_storage('audio.inventory', 'jellyfin')
    def test_invalid_pages_errors_and_switch_do_not_replace_results(self):
        previous = self.scan()['result']
        for code in (401, 403, 429, 503):
            self.pages['0'] = lambda start: self.page([], 0, code)
            self.assertEqual(self.scan()['result'], previous)
        for data in (lambda start: self.page([], 2), lambda start: self.page([dict(Id='same')], 2),
                     lambda start: self.page([dict(Id='x')]*501, 501)):
            self.pages['0'] = data
            state = self.scan()
            self.assertEqual(state['errorKey'], 'audio.error.jellyfin')
            self.assertEqual(state['result'], previous)

        def switch(start):
            self.media._api_key = 'changed'
            return self.page([], 0)

        self.pages['0'] = switch
        self.service.start('jellyfin', self.active, self.pid, scheduled=True)
        self.media._api_key = 'fiction-private-key'
        state = self.client.get(self.url).json
        self.assertEqual(state['errorKey'], 'audio.error.serverChanged')
        self.assertEqual(state['result'], previous)

    @expected_storage('audio.scan', 'disk')
    def test_legacy_fallback_publication_failure_orphan_recovery_and_delete(self):
        legacy = {'rows': [], 'completedAt': 'old'}
        config_store.put(result_key(self.pid), legacy)
        original = config_store.put

        def fail_publish(key, value):
            if key == PROFILES_KEY and value[self.pid].get('snapshot'):
                raise OSError('disk full')
            original(key, value)

        with patch.object(config_store, 'put', fail_publish):
            self.assertEqual(self.scan()['result'], legacy)
        crash = subprocess.run([sys.executable, '-c', """
import os
import sys
from app.services import audio_store, config_store
config_store._DATA_DIR = sys.argv[1]
with audio_store.build(sys.argv[2], sys.argv[3]) as abandoned:
    abandoned.append([({'id': 'lost', 'title': ''}, '{}')])
    os._exit(17)
""", str(self.root), self.scope, self.pid], timeout=10)
        self.assertEqual(crash.returncode, 17)
        self.assertEqual(self.client.get(self.url).json['result'], legacy)
        self.assertEqual(self.scan()['lastRun']['status'], 'completed')
        self.assertIsNone(config_store.get(result_key(self.pid)))
        with audio_store._connect(self.pid) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM audio_runs').fetchone()[0], 1)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.service.delete(self.scope, self.pid)
        self.assertFalse(self.db.exists())

    @expected_storage('audio.inventory', 'jellyfin')
    def test_profile_switch_to_two_libraries_only_on_success(self):
        previous = self.scan()['result']
        old_run = self.profile()['snapshot']
        self.service.save('jellyfin', self.active, dict(self.settings, libraries=['Films', 'Anime']), self.pid)
        self.assertEqual(self.client.get(self.url).json['result'], previous)
        self.pages['1'] = lambda start: self.page([], 0, 503)
        self.assertEqual(self.scan()['result'], previous)
        self.assertEqual(self.profile()['snapshot'], old_run)
        self.pages['1'] = [dict(Id='anime')]
        result = self.scan()['result']
        self.assertEqual(result['rows'][-1]['id'], 'anime')
        self.assertNotEqual(self.profile()['snapshot'], old_run)
        self.assertIsNone(config_store.get(result_key(self.pid)))
        self.assertEqual(self.service.status(self.scope, self.pid)['result'], result)

    def emby_profile(self, libraries):
        media = self.app.emby_service = EmbyService()
        media._server_url, media._api_key = self.media._server_url, self.media._api_key
        media._active_server, media.fetch_libraries = self.active, self.media.fetch_libraries
        profile = self.service.save('emby', self.active, dict(self.settings, libraries=libraries))
        return profile['id']

    def test_collection_memberships_are_loaded_from_owned_movies(self):
        pid = self.emby_profile(['Films'])
        self.pages['0'] = [dict(Id='movie-1')]
        self.pages[None] = [dict(Id='set', Name='Saga', ImageTags={'Primary': 'cover'})]
        self.pages['set'] = [dict(Id='movie-1'), dict(Id='other')]
        with patch.object(requests, 'get', wraps=self.fetch) as get:
            self.service.start('emby', self.active, pid, scheduled=True)
        result = self.client.get(f'/api/audio-analysis/{pid}?source=emby').json['result']
        self.assertEqual([row['id'] for row in result['rows']], ['movie-1'])
        [collection] = result['rows'][0]['collections']
        self.assertEqual((collection['id'], collection['name']), ('set', 'Saga'))
        self.assertIn('itemId=set&tag=cover', collection['posterUrl'])
        self.assertIn('source=emby', collection['posterUrl'])
        self.assertIn('#!/item?id=movie-1', result['rows'][0]['webUrl'])
        self.assertEqual(get.call_args.kwargs['params']['ParentId'], 'set')
        self.assertEqual(get.call_args.kwargs['headers'], {'X-Emby-Token': self.media._api_key})

    def test_shared_id_preserves_each_library_and_exclusion_order(self):
        self.pages['1'] = [dict(Id='a', Name='Second title'), dict(Id='solo')]
        self.service.save('jellyfin', self.active, dict(self.settings, libraries=['Films', 'Anime']), self.pid)
        result = self.scan()['result']
        self.assertEqual([(x['library'], x['id']) for x in result['rows']],
                         [('Films', 'a'), ('Films', 'b'), ('Anime', 'a'), ('Anime', 'solo')])
        first, _, shared, solo = result['rows']
        self.assertNotEqual(first['title'], shared['title'])
        self.assertNotEqual(first['languages'], shared['languages'])
        self.assertEqual(first['collections'], shared['collections'])
        self.assertEqual([x['id'] for x in shared['collections']], ['c', 'd'])
        self.assertEqual(solo['collections'], [])
        self.assertEqual(self.service.exclude(self.scope, self.pid, dict(key='item/a', excluded=True)),
                         {'item/a': 'Second title'})
        self.service.exclude(self.scope, self.pid, dict(key='collection/c', excluded=True))
        self.assertEqual(self.service.exclude(self.scope, self.pid, dict(key='item/a', excluded=False)),
                         {'collection/c': 'Saga'})
        emby = self.emby_profile(['Anime', 'Films'])
        self.service.start('emby', self.active, emby, scheduled=True)
        state = self.client.get(f'/api/audio-analysis/{emby}?source=emby').json
        self.assertEqual(state['profile']['exclusions'], {})
        self.assertEqual([x['library'] for x in state['result']['rows']], ['Anime']*2 + ['Films']*2)
        self.assertEqual(self.client.get(f'/api/audio-analysis/{emby}?source=jellyfin').status_code, 400)
        self.assertEqual(self.client.get(self.url).json['result'], result)

    def test_multilibrary_guards_include_all_occurrences(self):
        self.pages['1'] = [dict(Id='a')]
        self.service.save('jellyfin', self.active, dict(self.settings, libraries=['Films', 'Anime']), self.pid)
        previous = self.scan()['result']
        with patch('app.services.audio_analysis.AUDIO_ITEM_LIMIT', 2):
            self.assertEqual(self.scan()['errorKey'], 'audio.error.resultLimit')
        size = sum(len(json.dumps(dict(r, collections=[]))) + len(json.dumps(r['collections']))
                   for r in previous['rows'])
        with patch('app.services.audio_analysis.MAX_RESULT_BYTES', size - 1):
            failed = self.scan()
            self.assertEqual(failed['errorKey'], 'audio.error.resultLimit')
            self.assertEqual(failed['result'], previous)
        with patch('app.services.audio_analysis.MAX_RESULT_BYTES', size):
            self.assertEqual(self.scan()['lastRun']['status'], 'completed')

    def test_cancel_during_second_library_keeps_emby_result(self):
        pid = self.emby_profile(['Films', 'Anime'])
        scope = server_scope('emby', self.active, self.app.emby_service)
        self.service.start('emby', self.active, pid, scheduled=True)
        old = self.service.status(scope, pid)['result']
        observed = []

        def cancel(start):
            observed.append(self.service.status(scope, pid, True)['progress'])
            self.service.cancel(scope, pid)
            return self.page([], 0)

        self.pages['1'] = cancel
        self.service.start('emby', self.active, pid, scheduled=True)
        state = self.service.status(scope, pid)
        self.assertEqual(state['lastRun']['status'], 'cancelled')
        self.assertEqual(state['result'], old)
        self.assertEqual(observed[0]['library'], 'Anime')
        self.assertEqual(observed[0]['itemsProcessed'], 2)
        self.assertEqual(observed[0]['libraryItemsProcessed'], 0)
        self.assertEqual(observed[0]['processed'], 1)

    def test_tv_lookup_is_library_local_and_labels_survive_restart(self):
        self.libs.extend([dict(id=i, title=i, type='show') for i in ('A', 'B')])
        settings = dict(self.settings, name='TV', kind='tv', libraries=['A', 'B'])
        pid = self.service.save('jellyfin', self.active, settings)['id']
        url = f'/api/audio-analysis/{pid}?source=jellyfin'

        def fetch(url, *, params, **kwargs):
            library = params['ParentId']
            if params['IncludeItemTypes'] == 'Series':
                return self.page([dict(Id='s', ProductionYear=2001 if library == 'A' else 2011,
                                       ImageTags=dict(Primary=library))], 1)
            return self.page([dict(Id='e', SeriesId='s', SeriesName=library, ParentIndexNumber=0),
                              dict(Id='x', SeriesId='missing', SeriesName='Other', SeriesPrimaryImageTag='alt')], 2)

        with patch.object(requests, 'get', fetch):
            self.service.start('jellyfin', self.active, pid, scheduled=True)
        service = self.app.audio_analysis_service = AudioAnalysisService(self.app)
        rows = self.client.get(url).json['result']['rows']
        self.assertEqual([row['year'] for row in rows], [2001, None, 2011, None])
        self.assertIn('tag=A', rows[0]['posterUrl'])
        self.assertIn('tag=B', rows[2]['posterUrl'])
        self.assertIn('itemId=missing&tag=alt', rows[1]['posterUrl'])
        for key, name in [('show/s', 'B'), ('show/s/season/0', 'B'), ('show/missing/season/unknown', 'Other')]:
            self.assertEqual(service.exclude(self.scope, pid, dict(key=key, excluded=True))[key], name)
        with self.assertRaises(AudioAnalysisError):
            service.exclude(self.scope, pid, dict(key='show/s/season/1', excluded=True))
        service.delete(self.scope, pid)
        self.assertFalse(Path(audio_store._path(pid)).exists())

    def test_upgrade_v2_preserves_existing_movie_generation(self):
        expected = self.scan()['result']
        with audio_store._connect(self.pid) as db:
            db.execute('DROP TABLE audio_labels')
            db.execute('PRAGMA user_version=2')
        self.assertEqual(self.client.get(self.url).json['result'], expected)
        with audio_store._connect(self.pid) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_v1_upgrade_is_atomic_and_keeps_memberships(self):
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE audio_runs(run TEXT PRIMARY KEY, scope TEXT, profile TEXT, metadata TEXT);
            CREATE TABLE audio_movies(run TEXT, position INTEGER, media_id TEXT, title TEXT, payload TEXT,
                                      PRIMARY KEY(run,position), UNIQUE(run,media_id));
            CREATE TABLE audio_groups(run TEXT, position INTEGER, group_id TEXT, name TEXT, payload TEXT,
                                      complete INTEGER, PRIMARY KEY(run,position));
            CREATE TABLE audio_members(run TEXT, media_id TEXT, group_position INTEGER,
                                       FOREIGN KEY(run,media_id) REFERENCES audio_movies(run,media_id));
            CREATE INDEX audio_group_members ON audio_members(run,group_position);
            PRAGMA user_version=1;
            INSERT INTO audio_runs VALUES ('v1','scope','profile','{}');
            INSERT INTO audio_movies VALUES ('v1',0,'a','A','{"id":"a","collections":[]}');
            INSERT INTO audio_groups VALUES ('v1',0,'g','Group','{"id":"g"}',1);
            INSERT INTO audio_members VALUES ('v1','a',0);
            CREATE TABLE old_movies(dummy INTEGER);
        """)
        with self.assertRaises(sqlite3.OperationalError), audio_store._connect(self.pid):
            pass
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)
        self.assertEqual(db.execute('SELECT media_id FROM audio_members').fetchone()[0], 'a')
        db.execute('DROP TABLE old_movies')
        profile = dict(id=self.pid, scope='scope', snapshot='v1')
        with db:
            db.execute('UPDATE audio_runs SET profile=?', (self.pid,))
        for _ in range(2):
            with audio_store.read(profile) as (_, rows):
                self.assertEqual(list(rows), [dict(id='a', collections=[dict(id='g')])])
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    @expected_logs(
        'app.services.audio_store',
        'Isolated damaged Audio database audio_movies_audio_*.sqlite3.*.damaged',
    )
    def test_recover_aborted_run_and_quarantine_damaged_database(self):
        previous = self.scan()['result']
        with audio_store.build(self.scope, self.pid) as snapshot:
            snapshot.append([({'id': 'aborted', 'title': 'A'}, '{}')])
        audio_store.recover()
        self.assertEqual(self.client.get(self.url).json['result'], previous)
        with audio_store._connect(self.pid) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM audio_runs').fetchone()[0], 1)
        self.db.write_bytes(b'broken database header')
        audio_store.recover()
        self.assertFalse(self.db.exists())
        self.assertEqual(self.scan()['result']['rows'], previous['rows'])

    def test_attached_legacy_uri_is_read_only_even_with_escaped_path(self):
        source = self.root / 'old #1.sqlite3'
        with audio_store._connect(path=source, create=True):
            pass
        with audio_store._connect(path=self.root / 'new.sqlite3', create=True) as db:
            db.execute('ATTACH DATABASE ? AS legacy', (source.resolve().as_uri() + '?mode=ro',))
            self.assertEqual(db.execute('SELECT count(*) FROM legacy.audio_runs').fetchone(), (0,))
            with self.assertRaises(sqlite3.OperationalError) as error:
                db.execute('CREATE TABLE legacy.unexpected (id)')
            self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY)
        source.unlink()

    @expected_logs(
        'app.services.audio_store',
        'Audio migration deferred. Keeping the original database.',
        cause='OSError: interrupted',
    )
    def test_split_shared_database_retries_on_interruption(self):
        previous = self.scan()['result']['rows']
        second = self.service.save('jellyfin', self.active, dict(self.settings, name='Second'))['id']
        with patch.object(audio_store, '_path', return_value=str(self.db)):
            self.service.start('jellyfin', self.active, second, scheduled=True)
        old = self.root / 'scans.sqlite3'
        self.db.rename(old)
        self.assertEqual(self.client.get(self.url).json['result']['rows'], previous)
        with patch.object(audio_store, '_metadata', side_effect=OSError('interrupted')):
            config_store.recover_scans()
        self.assertTrue(old.exists())
        self.assertEqual(self.client.get(self.url).json['result']['rows'], previous)
        config_store.recover_scans()
        config_store.recover_scans()
        self.assertFalse(old.exists())
        self.assertEqual(self.client.get(self.url).json['result']['rows'], previous)
        for pid in (self.pid, second):
            with audio_store._connect(pid) as db:
                self.assertEqual(db.execute('SELECT profile FROM audio_runs').fetchall(), [(pid,)])
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    @expected_logs(
        'app.services.audio_store',
        'Isolated damaged Audio database audio_movies_audio_*.sqlite3.*.damaged',
    )
    def test_profiles_with_shared_library_keep_independent_files(self):
        self.scan()
        second = self.service.save('jellyfin', self.active, dict(self.settings, name='../Été?'))['id']
        self.service.start('jellyfin', self.active, second, scheduled=True)
        other = Path(audio_store._path(second))
        self.assertEqual(other.name, 'audio_movies_ete_' + second + '.sqlite3')
        self.assertEqual(other.parent, self.db.parent)
        self.service.save('jellyfin', self.active, dict(self.settings, name='New'), second)
        self.assertEqual(Path(audio_store._path(second)), other)
        self.db.write_bytes(b'damaged')
        audio_store.recover()
        self.assertTrue(other.is_file())
        with audio_store._connect(second) as db:
            self.assertEqual(db.execute('SELECT profile FROM audio_runs').fetchall(), [(second,)])

    @expected_storage('audio.scan', 'busy', sqlite=5)
    @expected_storage('audio.scan', 'full', sqlite=13)
    @expected_storage('audio.scan', 'sqlite')
    @expected_storage('audio.cleanup', 'sqlite')
    @expected_storage('audio.status', 'sqlite')
    def test_sqlite_lock_full_and_future_schema(self):
        previous = self.scan()['result']
        with audio_store._connect(self.pid) as lock, patch.object(audio_store, 'TIMEOUT', .01):
            lock.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.scan()['result'], previous)
            lock.rollback()
        append = audio_store.Snapshot.append

        def full(snapshot, batch, library_index):
            snapshot.db.execute('PRAGMA max_page_count=1')
            append(snapshot, [(batch[0][0], 'x' * 1024**2)], library_index)

        with patch.object(audio_store.Snapshot, 'append', full):
            state = self.scan()
            self.assertEqual(state['lastRun']['status'], 'failed')
            self.assertEqual(state['result'], previous)
        with audio_store._connect(self.pid) as db:
            db.execute('PRAGMA user_version=99')
        self.assertEqual(self.scan()['errorKey'], 'audio.error.sqlite')
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 99)

    def test_limit_with_collections_keeps_existing_result(self):
        previous = self.scan()['result']
        with patch('app.services.audio_analysis.MAX_RESULT_BYTES', 3000):
            self.boxes[0]['Name'] = 'x' * 3000
            state = self.scan()
        self.assertEqual(state['errorKey'], 'audio.error.resultLimit')
        self.assertEqual(state['result'], previous)

    def test_cleanup_protects_the_last_good_file_and_reclaims_empty_staging(self):
        expected = self.scan()['result']
        empty = self.db.with_suffix('.' + 'a' * 32 + '.sqlite3')
        empty.touch()
        audio_store.purge(self.scope, self.pid, 'b' * 32)
        self.assertEqual(self.client.get(self.url).json['result'], expected)
        audio_store.purge(self.scope, self.pid, self.profile()['snapshot'])
        self.assertFalse(empty.exists())
        self.assertEqual(self.client.get(self.url).json['result'], expected)

    def test_rotated_audio_file_retires_only_after_its_last_reader(self):
        expected = self.scan()['result']['rows']
        first = self.profile()
        with audio_store.read(first) as (_, rows), audio_store.row_reader(first) as fetch:
            with patch.object(audio_store, '_discard', side_effect=AssertionError('row deletion')):
                self.assertEqual(self.scan()['result']['rows'], expected)
                current = Path(audio_store._path(self.pid))
                self.assertNotEqual(current, self.db)
                self.assertIn(self.profile()['snapshot'], current.name)
                self.assertTrue(self.db.is_file())
                self.assertEqual(list(rows), expected)
                self.assertEqual(fetch([0]), expected[:1])
                self.assertEqual(self.scan()['result']['rows'], expected)
                self.assertFalse(current.exists())
                self.assertTrue(self.db.exists())
        self.assertFalse(self.db.exists())
        active = Path(audio_store._path(self.pid))
        self.assertEqual(list(active.parent.glob('*.sqlite3')), [active])
        self.service.delete(self.scope, self.pid)
        self.assertFalse(active.exists())

    def test_crash_before_profile_commit_and_after_commit_reclaims_only_unpublished_audio(self):
        expected = self.scan()['result']['rows']
        before = self.profile()['snapshot']
        for point in ('writing', 'sealed'):
            crash = subprocess.run([sys.executable, '-c', """
import os, sys
from app.services import audio_store, config_store
_, config_store._DATA_DIR, scope, profile, before, point = sys.argv
with audio_store.build(scope, profile, previous=before) as snap:
    snap.append([({'id': 'lost', 'title': ''}, '{}')])
    if point == 'writing':
        os._exit(17)
    snap.finish(dict(settings=dict(kind='movie')))
os._exit(18)
""", str(self.root), self.scope, self.pid, before, point], timeout=10)
            self.assertEqual(crash.returncode, 17 if point == 'writing' else 18)
            self.assertEqual(len(list(self.db.parent.glob('*.sqlite3'))), 2)
            config_store.recover_scans()
            self.assertEqual(list(self.db.parent.glob('*.sqlite3')), [self.db])
            self.assertEqual(self.client.get(self.url).json['result']['rows'], expected)
        # Simulate restart after the pointer has changed but before retirement.
        with patch.object(audio_store, 'purge'):
            self.pages['0'] = []
            self.assertEqual(self.scan()['result']['rows'], [])
        active = Path(audio_store._path(self.pid))
        self.assertTrue(active.exists() and self.db.exists())
        config_store.recover_scans()
        config_store.recover_scans()
        self.assertEqual(list(self.db.parent.glob('*.sqlite3')), [active])
        self.assertEqual(self.client.get(self.url).json['result']['rows'], [])

    @expected_storage('audio.scan', 'disk')
    def test_failed_publication_keeps_previous_sqlite_snapshot(self):
        previous = self.scan()['result']
        before = self.profile()['snapshot']
        original = config_store.put

        def fail(key, value):
            if key == PROFILES_KEY and value[self.pid].get('snapshot') != before:
                raise OSError('disk full')
            original(key, value)

        self.pages['0'] = []
        with patch.object(config_store, 'put', fail):
            state = self.scan()
        self.assertEqual(state['lastRun']['status'], 'failed')
        self.assertEqual(state['result'], previous)
        self.assertEqual(self.profile()['snapshot'], before)
        self.assertEqual(self.scan()['result']['rows'], [])
