import csv
import gzip
import io
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from flask import Flask

if __package__:
    from .expected_logs import expected_logs, expected_storage
else:
    from expected_logs import expected_logs, expected_storage

from app.blueprints.audio_analysis import audio_analysis_bp
from app.services import audio_analysis, audio_pages, audio_store, config_store


def movie(i, groups=('saga',), **changes):
    item = dict(id=str(i), library='A', title=f'Film {i:04}', year=2000 + i % 20, posterUrl=None,
                collections=[dict(id=k, name=k) for k in groups], languages=['en'], status='issues',
                unknown=None, missingPreferred=True, missing=['fr'], belowMinimum=True)
    return dict(item, **changes)


class MoviePagesTest(unittest.TestCase):
    def setUp(self):
        # Snapshot lookup, legacy fallback and cleanup all use the data root.
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.multiple(config_store, _DATA_DIR=tmp, _cache={}))
        app = Flask(__name__)
        app.register_blueprint(audio_analysis_bp, url_prefix='/')
        self.client = app.test_client()
        self.enterContext(patch('app.blueprints.audio_analysis._connection', return_value=('plex', {}, 'scope')))
        self.service = app.audio_analysis_service = audio_analysis.AudioAnalysisService(app)
        self.profile = dict(scope='scope', id='p', schedule=None, exclusions={})
        self.service._profiles = lambda: {'p': self.profile}
        self.addCleanup(audio_pages.projection.cache_clear)
        self.filters = dict(library='', query='', available='', missing='', missingPreferred=False,
                            monolingual=False, multilingualWithoutPreferred=False, languageCount=None,
                            unknown=False, inconsistent=False, grouped=False, view='matching')
        self.query = dict(filters=self.filters, sort='title', direction='asc', display='table',
                          excluded=False, page=1)

    def publish(self, items, warning=False, kind='movie'):
        with audio_store.build('scope', 'p') as snap:
            snap.append([(row, json.dumps(row)) for row in items])
            snap.finish(dict(settings=dict(kind=kind, minimum=1, multilingual=True), codes=['en', 'fr'],
                             collectionWarning=warning))
            self.profile['snapshot'] = snap.run
        self.query['snapshotId'] = audio_pages.generation(self.profile)

    def page(self, **args):
        response = self.client.post('/p/movies', json=dict(self.query, **args))
        self.assertEqual(response.status_code, 200, response.data[:200])
        return response.json

    @patch('app.services.storage_errors.time.sleep')
    @expected_storage('audio.movies', 'busy', sqlite=517)
    @expected_logs('app.services.storage_errors', 'operation=results_page category=busy attempt=[1-3]/3 sqlite=5')
    def test_transient_read_retry_revalidates_snapshot_and_stops_at_three(self, sleep):
        self.publish([movie(1)])
        busy = sqlite3.OperationalError('private')
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
        populate = audio_store.populate_projection
        with patch.object(audio_store, 'populate_projection', side_effect=[busy, busy, unittest.mock.DEFAULT],
                          wraps=populate) as read:
            self.page()
            self.assertEqual(read.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
        audio_pages.projection.cache_clear()
        with patch.object(audio_store, 'populate_projection', side_effect=busy) as read:
            self.assertGreaterEqual(self.client.post('/p/movies', json=self.query).status_code, 400)
            self.assertEqual(read.call_count, 3)
            read.reset_mock()
            sleep.side_effect = lambda _: self.publish([movie(2)])
            old = self.client.post('/p/movies', json=self.query)
            self.assertEqual(old.json['errorKey'], 'audio.error.exclusionMissing')
            self.assertEqual(read.call_count, 1)

    @patch('app.services.storage_errors.time.sleep')
    @expected_storage('audio.query', 'filters')
    def test_read_failures_are_distinct_redacted_and_only_locks_retry(self, sleep):
        self.publish([movie(1)])
        secret = 'https://private.invalid/?X-Plex-Token=secret'
        for code, key, status in ((sqlite3.SQLITE_FULL, 'full', 507), (sqlite3.SQLITE_BUSY, 'busy', 503),
                                  (sqlite3.SQLITE_LOCKED, 'busy', 503), (sqlite3.SQLITE_ERROR, 'sqlite', 500),
                                  (sqlite3.SQLITE_CORRUPT, 'corrupt', 500), (sqlite3.SQLITE_IOERR, 'disk', 500)):
            failure = sqlite3.DatabaseError(secret)
            failure.sqlite_errorcode = code
            with self.assertLogs('app.services.storage_errors') as logs, patch.object(
                    audio_store, 'populate_projection', side_effect=failure) as read:
                response = self.client.post('/p/movies', json=self.query)
            self.assertEqual(read.call_count, 3 if key == 'busy' else 1)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json['errorKey'], 'audio.error.' + key)
            self.assertIn('operation=audio.movies', str(logs.output))
            self.assertNotIn('private.invalid', str(logs.output) + str(response.json))
        invalid = self.client.post('/p/movies', json=dict(self.query, sort=secret))
        self.assertEqual(invalid.json['errorKey'], 'audio.error.filters')

    @expected_storage('audio.movies', 'busy', sqlite=5)
    @expected_logs('app.services.storage_errors', 'operation=results_page category=busy attempt=[1-3]/3 sqlite=5')
    def test_real_exclusive_lock_released_between_page_attempts(self):
        self.publish([movie(1)])
        with audio_store._connect('p') as writer, patch.object(audio_store, 'TIMEOUT', 0.01):
            writer.execute('BEGIN EXCLUSIVE')
            with patch('app.services.storage_errors.time.sleep', side_effect=lambda delay: writer.rollback()) as wait:
                self.assertEqual(self.page()['total'], 1)
            wait.assert_called_once()

    def test_compressed_audio_rows_round_trip_with_legacy_text_and_projection_fallback(self):
        rows = [movie(1, (), title='Évasion ' * 60), movie(2), movie(3, ())]
        self.publish(rows)
        with audio_store._connect('p') as db, db:
            db.execute('UPDATE audio_movies SET payload=? WHERE position=2', (json.dumps(rows[2]),))
            self.assertEqual(list(db.execute('SELECT typeof(payload) FROM audio_movies ORDER BY position')),
                             [('blob',), ('text',), ('text',)])
        with audio_store.read(self.profile) as (_, items):
            self.assertEqual(list(items), rows)
        self.filters['grouped'] = True
        expected = self.page()
        with audio_store._connect('p') as db, db:
            db.execute('DELETE FROM audio_fields')
        audio_pages.projection.cache_clear()
        self.assertEqual(self.page(), expected)
        with audio_store._connect('p') as db, db:
            db.execute('UPDATE audio_movies SET payload=? WHERE position=0', (b'broken',))
        with audio_store.read(self.profile) as (_, items):
            with self.assertRaises(sqlite3.DatabaseError):
                list(items)

    def test_compressed_rows_decode_only_visible_positions(self):
        self.publish([movie(i, (), title=f'{i:04}' + 'z' * 300) for i in range(160)])
        with patch.object(audio_store, '_row_json', wraps=audio_store._row_json) as decode:
            self.assertEqual(len(self.page()['groups']), 50)
            self.assertEqual(decode.call_count, 50)

    def test_projection_hints_are_private_optional_and_scoped_to_one_run(self):
        self.publish([movie(1, ()), movie(2, ())])
        first = self.page()
        with audio_store.read(self.profile) as (meta, _):
            self.assertNotIn('_projection', meta)
        with audio_store._connect('p') as db, db:
            row = db.execute('SELECT metadata FROM audio_runs').fetchone()
            meta = json.loads(row[0])
            self.assertEqual(meta.pop('_projection'), dict(inline=False, simple=True, library=True,
                                                           series_title=True, available=['en']))
            db.execute('UPDATE audio_runs SET metadata=?', (json.dumps(meta),))
        audio_pages.projection.cache_clear()
        self.assertEqual(self.page(), first)
        self.publish([movie(3, ('Été',), title='Évasion')])
        for query in ('été', 'évasion'):
            self.filters['query'] = query
            self.assertEqual(self.page()['groups'][0]['title'], 'Évasion')

    def test_repeated_publication_retires_only_old_index_and_bounds_cache(self):
        for cycle in range(16):
            # Cross the cleanup chunk boundary, then alternate shorter generations.
            count = audio_store.BATCH_SIZE * 4 + 1 if cycle == 0 else 51 + cycle % 2
            self.publish([movie(i, (), title=f'{cycle}-{i:03}') for i in range(count)])
            audio_store.purge('scope', 'p', self.profile['snapshot'])
            with audio_store._connect('p') as db:
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
                self.assertEqual(db.execute('SELECT run FROM audio_field_runs').fetchall(),
                                 [(self.profile['snapshot'],)])
                self.assertEqual(db.execute('SELECT count(*) FROM audio_fields').fetchone()[0], count)
            page = self.page()
            self.assertEqual(page['total'], count)
            self.assertEqual(page['groups'][0]['title'], f'{cycle}-000')
            self.assertEqual(len(audio_pages.projection.entries), 1)

    @expected_storage('audio.movies', 'full', sqlite=13)
    def test_retirement_keeps_active_readers_and_full_disk_does_not_poison_next_page(self):
        self.publish([movie(1)])
        self.page()
        old = audio_pages.projection('scope', 'p', self.profile['snapshot'])
        self.publish([movie(2)])
        self.page()
        self.assertEqual(old.db.execute('SELECT item FROM movie').fetchone()[0], 'item/1')
        current = audio_pages.projection('scope', 'p', self.profile['snapshot'])
        full = sqlite3.OperationalError('full')
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        with patch.object(current, '_rank', side_effect=full):
            error = self.client.post('/p/movies', json=dict(self.query, direction='desc'))
        self.assertEqual(error.status_code, 507)
        self.assertIsNone(current.db)
        self.assertEqual(self.page()['total'], 1)
        self.assertEqual(current.db.execute('SELECT item FROM movie').fetchone()[0], 'item/2')

    def test_french_and_english_title_order_across_page_boundaries(self):
        punctuation = ['A Film', 'A_Film', 'A-Film', 'A.Film', "A'Film"]
        accented = ['Ecole', 'École', 'Ècole', 'Êcole', 'Ëcole', 'Oeuvre', 'Œuvre', 'Ours', 'Zorro']
        mixed = punctuation[:3] + ['A…Film'] + punctuation[3:] + accented
        for titles in (punctuation, mixed):
            expected = ['0'] * 48 + titles
            self.publish([movie(i, (), title=t) for i, t in enumerate(reversed(expected))])
            for direction in ('asc', 'desc'):
                actual = [g['title'] for p in (1, 2)
                          for g in self.page(direction=direction, page=p)['groups']]
                self.assertEqual(actual, expected if direction == 'asc' else expected[::-1])
        self.assertEqual(audio_pages.sort_key('École'), audio_pages.sort_key('E\u0301cole'))
        self.assertEqual(audio_pages.sort_key('\ufeff=42'), audio_pages.sort_key('=42'))

    def episodes(self, **args):
        response = self.client.post('/p/episodes', json=dict(self.query, **args))
        self.assertEqual(response.status_code, 200, response.data[:200])
        return response.json

    def test_compressed_inline_page_matches_legacy_and_compact_keys(self):
        self.publish([movie(i, (), seriesId='s', seriesTitle='Saga', season=1, episode=i)
                      for i in range(1, 101)], kind='tv')
        self.filters['grouped'] = True
        query = dict(self.query, inline=True)
        expected = self.client.post('/p/episodes', json=query)
        self.assertEqual(expected.status_code, 200)
        group = expected.json['groups'][0]
        first = group['seasons'][0]['rows']
        self.assertEqual(len(first), 60)
        compact = self.client.post('/p/episodes', json=dict(query, compact=True))
        self.assertLess(len(compact.data), len(expected.data))
        decoded = compact.json
        season = decoded['groups'][0]['seasons'][0]
        data = season.pop('compact')
        season['rows'] = [dict(data['templates'][i], **fields) for i, fields in data['episodes']]
        self.assertEqual(decoded, expected.json)
        rest = self.episodes(group=group['key'], season=1, offset=len(first))['rows']
        self.assertEqual([row['id'] for row in first + rest], [str(i) for i in range(1, 101)])
        for legacy in (False, True):
            if legacy:
                with audio_store._connect('p') as db, db:
                    db.execute('UPDATE audio_fields SET run=?', (self.profile['snapshot'],))
                    db.execute('DROP TABLE audio_field_runs')
            audio_pages.projection.cache_clear()
            response = self.client.post('/p/episodes', json=query, headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(response.headers['Content-Encoding'], 'gzip')
            self.assertEqual(gzip.decompress(response.data), expected.data)

    def test_inline_episodes_fall_back_for_distinct_versions_and_keep_exclusion_rules(self):
        rows = [movie(i, (), episode=i, versions=[dict(languages=[str(i)])]) for i in range(12)]
        season = dict(rows=[])
        audio_pages.inline_episodes(season, rows, True)
        self.assertEqual(season, dict(rows=rows))
        for i, row in enumerate(rows):
            row.update(versions=[dict(languages=['es'])], rules=[dict(key=f'item/{i}')])
        season = dict(rows=[])
        audio_pages.inline_episodes(season, rows, True)
        data = season['compact']
        self.assertEqual(len(data['templates']), 1)
        self.assertEqual([dict(data['templates'][i], **fields) for i, fields in data['episodes']], rows)

    def test_flat_search_matches_unicode_collections_once_and_respects_exclusions(self):
        self.profile['exclusions'] = {'collection/other': 'Other'}
        self.publish([movie(1, ('Été', 'Été 2')), movie(2, ('Été', 'other')), movie(3, (), title='ÉTÉ')])
        self.filters['query'] = 'été'
        self.assertCountEqual([g['rows'][0]['id'] for g in self.page()['groups']], ['1', '3'])
        self.filters['grouped'] = 'standalone'
        self.assertEqual([g['rows'][0]['id'] for g in self.page()['groups']], ['3'])

    def test_tv_links_use_visible_positions_including_zero_and_separate_first_matches(self):
        rows = [movie(i, (), seriesId='s', seriesTitle='Saga', season=1, episode=i,
                      posterUrl='affiche' if i == 0 else None, seriesWebUrl='série' if i == 1 else None,
                      seasonWebUrl='saison' if i == 2 else None) for i in range(3)]
        self.publish(rows, kind='tv')
        self.filters.update(grouped=True)
        group = self.episodes()['groups'][0]
        self.assertEqual((group['posterUrl'], group['webUrl']), ('affiche', 'série'))
        self.assertEqual(group['seasons'][0]['webUrl'], 'saison')
        self.assertEqual(self.episodes(group=group['key'])['seasons'][0]['webUrl'], 'saison')
        db = audio_pages.projection('scope', 'p', self.profile['snapshot']).db
        self.assertEqual(tuple(db.execute('SELECT series_poster,series_url FROM movie WHERE pos=0').fetchone()),
                         (0, None))

    def test_repeated_link_positions_are_local_to_each_batch_and_survive_filtering(self):
        rows = [movie(i, (), seriesId='s', seriesTitle='Saga', season=1, episode=i,
                      posterUrl='cover', seriesWebUrl='show', seasonWebUrl='season') for i in range(4)]
        with audio_store.build('scope', 'p') as snap:
            for batch in (rows[:2], rows[2:]):
                snap.append([(row, json.dumps(row)) for row in batch])
            snap.finish(dict(settings=dict(kind='tv'), codes=['en'], collectionWarning=False))
            self.profile['snapshot'] = snap.run
        with audio_store._connect('p') as db:
            self.assertEqual(db.execute('SELECT poster FROM audio_fields ORDER BY position').fetchall(),
                             [('cover',), (0,), ('cover',), (2,)])
        self.query['snapshotId'] = audio_pages.generation(self.profile)
        self.filters.update(grouped=True, query='0003')
        group = self.episodes()['groups'][0]
        self.assertEqual((group['posterUrl'], group['webUrl'], group['seasons'][0]['webUrl']),
                         ('cover', 'show', 'season'))

    @expected_storage('audio.query', 'filters')
    def test_series_diagnostics_and_bounded_seasons(self):
        rows = [movie(i, (), seriesId='s', seriesTitle='Saga', season=0, episode=125-i,
                      seriesWebUrl='show', seasonWebUrl='specials') for i in range(125)]
        rows[0].update(status='compliant', languages=['fr'])
        self.publish(rows, kind='tv')
        self.assertEqual(self.client.get('/p?paged=true').json['result']['rows'], [])
        with self.client.get('/p') as response:
            self.assertEqual(len(response.json['result']['rows']), 125)
        self.filters.update(grouped=True, query='0000')
        group = self.episodes()['groups'][0]
        self.assertEqual((group['shown'], group['count'], group['status']), (1, 125, 'issues'))
        self.assertTrue(group['inconsistent'])
        self.assertEqual(group['webUrl'], 'show')
        self.assertEqual(group['seasons'][0], dict(key='show/s/season/0', number=0, status='issues',
                                                   webUrl='specials', count=1, rows=[]))
        self.filters.update(view='all')
        page = self.episodes(group=group['key'], season=0)
        self.assertEqual([r['episode'] for r in page['rows']], list(range(1, 61)))
        self.assertEqual(len(self.episodes(group=group['key'], season=0, offset=120)['rows']), 5)
        self.assertEqual(self.client.post('/p/movies', json=self.query).status_code, 400)

    def test_tv_rules_and_missing_episode_numbers(self):
        self.profile['exclusions'] = {'show/s/season/unknown': 'Saga', 'item/1': 'First', 'show/z': 'Lost'}
        self.publish([movie(i, (), seriesId='s', seriesTitle='Saga', season=None, episode=None)
                      for i in range(2)], kind='tv')
        self.filters['grouped'] = True
        self.assertEqual(self.episodes()['total'], 0)
        page = self.episodes(excluded=True)
        lost, group = page['groups']
        self.assertEqual(lost['unavailable']['scope'], 'show')
        self.assertEqual((group['excludedEpisodes'], group['excludedSeasons']), (1, 1))
        rows = self.episodes(excluded=True, group=group['key'], season=None)['rows']
        self.assertEqual([r['scope'] for r in rows[1]['rules']], ['episode', 'season'])
        self.assertEqual(page['scopes']['show/s/season/unknown']['count'], 2)

    def test_tv_deep_pages_and_series_search_in_flat_mode(self):
        self.publish([movie(i, (), seriesId=str(i), seriesTitle='Saga', season=1, episode=1)
                      for i in range(125)], kind='tv')
        self.filters['query'] = 'SAGA'
        self.assertEqual(len(self.episodes(display='cards', page=3)['groups']), 5)
        self.filters['grouped'] = True
        self.assertEqual(len(self.episodes(page=3)['groups']), 25)

    def test_many_seasons_shared_series_and_first_title(self):
        rows = [movie(i, (), seriesId='s', seriesTitle='Other' if i else 'Original',
                      season=i, episode=1) for i in range(65)]
        rows.append(movie(0, (), seriesId='s', seriesTitle='Original', library='B', season=0, episode=1))
        with audio_store.build('scope', 'p') as snap:
            snap.append([(row, json.dumps(row)) for row in rows[:-1]])
            snap.append([(rows[-1], json.dumps(rows[-1]))], library_index=1)
            snap.finish(dict(settings=dict(kind='tv'), codes=['en'], collectionWarning=False))
            self.profile['snapshot'] = snap.run
        self.query['snapshotId'] = audio_pages.generation(self.profile)
        self.filters.update(grouped=True, query='original')
        page = self.episodes()
        self.assertEqual((page['total'], page['count']), (2, 66))
        self.assertEqual(page['scopes']['show/s/season/0']['libraries'], ['A', 'B'])
        group = page['groups'][0]
        self.assertEqual(len(group['seasons']), 60)
        tail = self.episodes(group=group['key'], offset=60)
        self.assertEqual([s['number'] for s in tail['seasons']], [60, 61, 62, 63, 64])

    def test_tv_search_uses_first_eligible_name_and_preserves_diagnostics(self):
        self.profile['exclusions'] = {'item/1': 'Pilot'}
        self.publish([movie(1, (), seriesId='s', seriesTitle='Hidden', season=0, episode=1),
                      movie(2, (), seriesId='s', seriesTitle='Été', season=1, episode=2),
                      movie(3, (), seriesId='s', seriesTitle='Alias', season=1, episode=3,
                            title='100%_complete', languages=['fr'], status='compliant')], kind='tv')
        self.filters.update(grouped=True, query='  ÉTÉ  ')
        self.assertEqual(self.episodes()['count'], 2)
        self.filters.update(query='alias')
        group = self.episodes()['groups'][0]
        self.assertEqual((group['title'], group['count'], group['shown']), ('Été', 2, 1))
        self.assertTrue(group['inconsistent'])
        self.filters.update(query='%_')
        self.assertEqual(self.episodes()['count'], 1)
        self.filters.update(view='all')
        self.assertEqual(self.episodes()['count'], 2)
        self.filters.update(query='hidden')
        self.assertEqual(self.episodes()['count'], 0)
        self.assertEqual(self.episodes(excluded=True)['count'], 1)

    def test_tv_native_search_and_rule_priority(self):
        self.publish([movie(i, (), seriesId='s', seriesTitle=title, season=0, episode=i)
                      for i, title in enumerate(('First', 'Second', 'Third'))], kind='tv')
        self.filters.update(grouped=True, query='FIRST')
        self.assertEqual(self.episodes()['count'], 3)
        index = audio_pages.projection('scope', 'p', self.profile['snapshot'])
        index.db.create_function('fold', 1, lambda _: self.fail('unexpected Python fold'))
        self.filters.update(query='Film 0001')
        self.assertEqual(self.episodes()['count'], 1)
        self.filters.update(grouped=False, query='sECOND')
        self.assertEqual(self.episodes()['count'], 1)
        index.db.create_function('fold', 1, str.lower)
        self.profile['exclusions'] = {'item/0': 'Z', 'item/1': 'A', 'item/2': 'B'}
        self.query['snapshotId'] = audio_pages.generation(self.profile)
        self.filters.update(grouped=True)
        page = self.episodes(excluded=True)
        self.assertEqual((page['groups'][0]['title'], page['count']), ('Second', 3))

    def test_group_lookup_is_scoped_to_library_and_handles_missing_series_ids(self):
        self.publish([movie(1, (), seriesId='s', seriesTitle='Été', season=1, episode=1),
                      movie(2, (), seriesId='s', seriesTitle='Other', library='B', season=1, episode=2),
                      movie(3, (), title='ÉtÉ', season=None, episode=None)], kind='tv')
        self.filters.update(grouped=True, query='été')
        page = self.episodes()
        self.assertEqual(page['count'], 2)
        self.assertEqual({group['exclusion'] for group in page['groups']}, {'show/s', 'item/3'})
        self.assertEqual([group['libraries'] for group in page['groups']], [['A'], ['A']])
        self.filters.update(query='other')
        self.assertEqual(self.episodes()['groups'][0]['libraries'], ['B'])
        self.filters.update(query='absent')
        self.assertEqual(self.episodes()['groups'], [])

    def test_summary_pages_cards_and_legacy_api(self):
        self.publish([movie(i) for i in range(125)])
        with self.client.get('/p') as response:
            self.assertEqual(len(response.json['result']['rows']), 125)
        self.assertEqual(self.client.get('/p?paged=true').json['result']['rows'], [])
        self.assertNotIn('result', self.client.get('/p?summary=true').json)
        self.assertEqual(len(self.page()['groups']), 50)
        self.assertEqual(self.page(page=99)['page'], 3)
        self.assertEqual(len(self.page(page=3, display='cards')['groups']), 5)
        self.assertEqual(self.page(page=2, display='cards')['groups'][0]['title'], 'Film 0060')
        self.assertEqual(self.page(direction='desc')['groups'][0]['title'], 'Film 0124')

    def test_shared_collections_all_and_global_diagnostics(self):
        self.publish([movie(1, ('saga', 'other')), movie(2, library='B', languages=['fr'], status='compliant'),
                      movie(3, ()), movie(4, unknown='unavailable', status='undetermined')])
        self.filters.update(grouped=True)
        page = self.page()
        self.assertEqual((page['count'], page['collections'], page['issues'], page['undetermined']), (3, 2, 1, 1))
        self.filters.update(inconsistent=True, library='A', query='0001')
        group = self.page()['groups'][0]
        self.assertEqual((group['count'], group['shown'], group['libraries']), (3, 1, ['A', 'B']))
        self.assertEqual(len(self.page(group=group['key'], complete=True)['rows']), 3)
        self.filters['view'] = 'all'
        self.assertEqual(self.page()['count'], 2)
        self.assertEqual(self.page()['scopes']['collection/saga'], dict(count=3, libraries=['A', 'B']))

    def test_giant_children_and_duplicate_membership_export(self):
        self.publish([movie(i, ('one', 'two')) for i in range(1001)])
        self.filters['grouped'] = True
        page = self.page()
        self.assertEqual(page['count'], 1001)
        group = page['groups'][0]
        self.assertEqual(len(group['rows']), 60)
        self.assertEqual(self.page(group=group['key'], offset=1000)['rows'][0]['id'], '1000')
        keys = ('version compliant issues undetermined missingNames noKnownLanguage notMultilingual '
                'needsLanguages metadataUnavailable unspecifiedLanguage untitled unnamedCollection').split()
        query = dict(self.query, columns=list('ABCDEFG'), labels={k: k for k in keys},
                     language='fr', languages={'fr': 'français'})
        with self.client.post('/p/movies', json=dict(query, format='csv')) as response:
            rows = list(csv.reader(io.StringIO(response.data.decode('utf-8-sig'))))
            self.assertEqual([r[0] for r in rows[1:]], [f'Film {i:04}' for i in range(1001)])
        with self.client.post('/p/movies', json=dict(query, format='xlsx')) as response:
            with ZipFile(io.BytesIO(response.data)) as archive:
                self.assertEqual(archive.read('xl/worksheets/sheet1.xml').count(b'<row '), 1002)

    def test_exclusions_inheritance_missing_and_stale_generation(self):
        self.profile['exclusions'] = {'collection/saga': 'Saga', 'item/old': 'Absent'}
        self.publish([movie(1, ('saga', 'other')), movie(2, ('other',))])
        self.filters.update(grouped=True)
        self.assertEqual(self.page()['count'], 1)
        page = self.page(excluded=True)
        self.assertEqual(page['total'], 2)
        self.assertEqual(page['groups'][0]['unavailable']['label'], 'Absent')
        row = page['groups'][1]['rows'][0]
        self.assertEqual([c['id'] for c in row['collections']], ['saga'])
        self.assertEqual(row['rules'][0]['label'], 'Saga')
        self.profile['exclusions'].clear()
        self.assertEqual(self.client.post('/p/movies', json=self.query).status_code, 400)
        data = dict(key='item/1', excluded=True, snapshotId=self.query['snapshotId'])
        self.assertEqual(self.client.put('/p/exclusions', json=data).status_code, 400)
        self.assertFalse(self.profile['exclusions'])

    def test_excluded_children_follow_rule_then_title_order(self):
        self.profile['exclusions'] = {'collection/saga': 'Saga', 'item/4': 'First'}
        self.publish([movie(3), movie(2), movie(4)])
        self.filters['grouped'] = True
        rows = self.page(excluded=True)['groups'][0]['rows']
        self.assertEqual([row['id'] for row in rows], ['4', '2', '3'])

    def test_search_filters_versions_and_null_year(self):
        self.publish([movie(1, (), title="Été d'Anna", year=None),
                      movie(2, versions=[dict(languages=['fr', 'en']), dict(languages=['en'])]),
                      movie(3, unknown='unavailable', status='undetermined')], warning=True)
        for direction in ('asc', 'desc'):
            self.assertIsNone(self.page(sort='year', direction=direction)['groups'][-1]['year'])
        self.filters.update(grouped='standalone', query="ÉTÉ D'")
        self.assertEqual(self.page()['count'], 1)
        self.filters.update(grouped=False, query='saga', available='en', missing='fr', languageCount=2,
                            missingPreferred=True, multilingualWithoutPreferred=True)
        self.assertEqual(self.page()['groups'][0]['rows'][0]['id'], '2')
        self.filters.update(monolingual=True)
        self.assertEqual(self.page()['total'], 0)

    def test_flat_pages_and_sort_reuse_positions_without_copying_details(self):
        self.publish([movie(i) for i in range(125)])
        self.page()
        index = audio_pages.projection('scope', 'p', self.profile['snapshot'])
        self.assertNotIn('payload', [row[1] for row in index.db.execute('PRAGMA table_info(movie)')])
        calls = []
        index.db.set_trace_callback(calls.append)
        data = self.page(direction='desc', page=2)
        self.assertEqual(data['groups'][0]['title'], 'Film 0074')
        self.assertFalse(any('DROP TABLE IF EXISTS matches' in q for q in calls))
        self.assertEqual(self.page(sort='issues')['count'], 125)
        self.assertEqual(self.page(sort='library')['count'], 125)
        self.assertEqual(self.page()['groups'][0]['title'], 'Film 0000')

    def test_source_positions_and_batch_order(self):
        self.publish([movie(i) for i in range(510)])
        with audio_store.row_reader(self.profile) as fetch:
            self.assertEqual([r['id'] for r in fetch([509, 0, 501])], ['509', '0', '501'])
            self.assertEqual([r['id'] for r in fetch([499, 500, 501])], ['499', '500', '501'])
            self.assertEqual(fetch([]), [])
            with self.assertRaises(ValueError):
                fetch(list(range(501)))
        with audio_store._connect(self.profile['id']) as db, db:
            db.execute('DELETE FROM audio_movies WHERE position=2')
        self.assertEqual(self.page()['groups'][2]['rows'][0]['id'], '3')

    def test_publication_during_page_or_export_never_returns_mixed_data(self):
        self.publish([movie(i) for i in range(501)])
        keys = ('version compliant issues undetermined missingNames noKnownLanguage notMultilingual '
                'needsLanguages metadataUnavailable unspecifiedLanguage untitled unnamedCollection').split()
        original = audio_store._positioned_rows
        for fmt in (None, 'csv', 'xlsx'):
            self.page()
            token = self.profile['snapshot']

            def retire(*args, **kwargs):
                yield from original(*args, **kwargs)
                self.profile['snapshot'] = 'new'

            with patch.object(audio_store, '_positioned_rows', retire):
                query = dict(self.query, format=fmt, columns=list('ABCDEFG'), language='en',
                             languages={}, labels={k: k for k in keys})
                with self.client.post('/p/movies', json=query) as response:
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json['errorKey'], 'audio.error.exclusionMissing')
            self.profile['snapshot'] = token

    def test_native_order_matches_reference_including_case_accents_and_empty_years(self):
        names = ['Beta', 'Alpha', 'alpha', 'alPha', 'ALPHA', 'aa', 'A', 'Film 10', 'film 2', '']
        for titles in (names, names + ['Été', "L'été", 'Œuvre', 'e\u0301te\u0301']):
            items = [movie(i, (), title=t, year=2020 if i % 2 else None,
                           library='b' if i % 3 else 'B', status='issues' if i % 2 else 'compliant')
                     for i, t in enumerate(titles * 2)]
            self.publish(items)
            title = lambda r: (audio_pages.sort_key(r['title']), audio_pages.sort_key(r['library']))
            for direction in ('asc', 'desc'):
                for sort in ('title', 'library', 'issues', 'year'):
                    expected = sorted(items, key=title, reverse=sort == 'title' and direction == 'desc')
                    if sort != 'title':
                        key = {'library': lambda r: audio_pages.sort_key(r['library']),
                               'issues': lambda r: r['status'] == 'issues', 'year': lambda r: r['year'] or 0}[sort]
                        expected.sort(key=key, reverse=direction == 'desc')
                        if sort == 'year':
                            expected.sort(key=lambda r: r['year'] is None)
                    page = self.page(direction=direction, sort=sort)
                    self.assertEqual([g['rows'][0]['id'] for g in page['groups']], [r['id'] for r in expected])

    def test_projection_reads_complete_memberships_only_and_detaches(self):
        self.publish([movie(1, ()), movie(2, ('inline',))])
        with audio_store._connect(self.profile['id']) as db:
            snap = audio_store.Snapshot(db, self.profile['snapshot'])
            snap.add_groups(0, [dict(id='live', name='Saga', posterUrl='cover'), dict(id='partial', name='Other')])
            snap.add_members(0, [dict(Id='1')])
            snap.add_members(1, [dict(Id='2')])
            snap.complete_group(0)
        self.filters['grouped'] = True
        page = self.page()
        self.assertEqual([g['exclusion'] for g in page['groups']], ['collection/inline', 'collection/live'])
        self.assertEqual(page['groups'][1]['posterUrl'], 'cover')
        index = audio_pages.projection('scope', 'p', self.profile['snapshot'])
        self.assertNotIn('saved', [r[1] for r in index.db.execute('PRAGMA database_list')])
        self.filters['grouped'] = 'standalone'
        self.assertEqual(self.page()['total'], 0)

    def test_empty_query_skips_folding_and_version_signatures_are_order_independent(self):
        first = [dict(languages=['fr', 'en']), dict(languages=['de'])]
        self.publish([movie(1, versions=first), movie(2, versions=first[::-1] + first),
                      movie(3, unknown='unavailable', languages=[])])
        self.page()
        index = audio_pages.projection('scope', 'p', self.profile['snapshot'])
        calls = []
        index.db.create_function('fold', 1, lambda title: calls.append(title) or title.lower())
        self.filters.update(grouped=True, languageCount=2)
        group = self.page()['groups'][0]
        self.assertFalse(group['inconsistent'])
        self.assertEqual(group['shown'], 2)
        self.assertEqual(calls, [])

    @expected_storage('audio.query', 'filters')
    def test_reject_invalid_queries_and_cross_scope(self):
        self.publish([movie(1)])
        for kw in (dict(page=True), dict(page=-1), dict(sort='DROP'), dict(offset=-1), dict(excluded='true'),
                   dict(filters={}), dict(snapshotId='wrong'), dict(format='xlsx')):
            self.assertEqual(self.client.post('/p/movies', json=dict(self.query, **kw)).status_code, 400)
        self.profile['scope'] = 'different'
        self.assertEqual(self.client.post('/p/movies', json=self.query).status_code, 400)
