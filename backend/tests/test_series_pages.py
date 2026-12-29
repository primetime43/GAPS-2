import csv
import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from app.blueprints.recommendations import recommendations_bp
from app.blueprints.tvdb import tvdb_bp
from app.services import config_store, movie_pages, movie_store


class SeriesResultsTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(recommendations_bp)
        app.register_blueprint(tvdb_bp, url_prefix='/tv')
        self.client = app.test_client()
        self.store = {}
        self.enterContext(patch.object(config_store, 'get', self.store.get))
        self.enterContext(patch.object(config_store, 'put', self.store.__setitem__))
        self.addCleanup(movie_pages._indexes.clear)
        rows = [dict(name=f'Show {i}', tvdbId=i+100, tmdbId=i, year='2002',
                     franchiseName='Family', recommendationSource='Original',
                     libraries=['A', 'B']) for i in range(1, 102)]
        rows.extend([dict(name='Repeat', tvdbId=101, tmdbId=1, year='',
                          franchiseName='Recommended from Old', releaseDate='2003-02-01'),
                     dict(name='Later', tvdbId=202, tmdbId=102, year='2020', releaseDate='2030-01-01'),
                     dict(name='Unknown', tvdbId=203, tmdbId=103, year='')])
        self.data = dict(status='done', completed_at='now', libraries=['A', 'B', 'C'],
                         gaps=movie_store.Rows(rows))
        app.tmdb_service = SimpleNamespace(last_completed_tv_scan=self.data)
        app.tvdb_service = SimpleNamespace(last_completed_scan=self.data)

    def query(self, provider):
        res = self.client.get('/tv/scan/progress?completed=true&paged=true&provider=' + provider)
        self.assertEqual(res.json['gaps'], [])
        return dict(snapshotId=res.json['snapshotId'], page=1, display='table', view='missing',
                    excluded=False, future=True, imdb=True, today='2026-12-29', year=2026,
                    unknown='Unknown', outside='Other', library='', search='', minRating=9,
                    minVotes=100, sort='default', ratingSource='imdb', seriesPrefix='De ',
                    seriesProvider=provider, options=True)

    def post(self, q, **changes):
        return self.client.post('/results', json=dict(q, **changes))

    def test_scopes_and_exports(self):
        for provider, label in [('tmdb', 'De Original'), ('tvdb', 'Family')]:
            q = self.query(provider)
            page = self.post(q).json
            self.assertEqual(page['libraries'], ['A', 'B', 'C'])
            self.assertEqual(page['seriesYears'], ['2020', '2003', '2002'])
            self.assertIn(label, page['seriesGroups'])
            self.assertEqual(page['missingCount'], 103)
            self.assertEqual(self.post(q, seriesYear='2003').json['missingCount'], 1)
            self.assertEqual(self.post(q, library='C').json['missingCount'], 0)
            self.assertEqual(self.post(q, search=label.lower()).json['missingCount'], 101)
            self.assertEqual(len(self.post(q, seriesGroup=label, display='cards').json['groups'][0]['gaps']), 60)
            with self.post(q, seriesGroup=label, format='csv', page=2) as res:
                self.assertEqual(len(list(csv.reader(io.StringIO(res.data.decode('utf-8-sig'))))), 102)
        self.assertIn('De Old', self.post(self.query('tmdb')).json['seriesGroups'])

    def test_provider_and_rule_isolation(self):
        a, b = self.query('tmdb'), self.query('tvdb')
        self.assertNotEqual(a['snapshotId'], b['snapshotId'])
        self.assertEqual(self.post(a, seriesProvider='tvdb').status_code, 409)
        for q, key, group in [(a, 'ignored_tmdb_shows', 'De Original'), (b, 'ignored_shows', 'Family')]:
            preview = self.post(q, action='preview', group=group).json
            self.assertEqual(preview['count'], 101)
            self.assertEqual(preview['shared'], ['A', 'B'])
            self.assertEqual(self.post(q, action='apply', group=group,
                                       signature=preview['signature']).status_code, 200)
            self.assertEqual(len(self.store[key]), 101)
            excluded = self.post(q, excluded=True).json
            self.assertEqual(excluded['exclusionCount'], 101)
            self.assertEqual(excluded['resultEntryCount'], 102)
        self.assertNotIn('ignored_movies', self.store)
        self.store['ignored_shows'] = [888]
        orphan = self.post(b, excluded=True).json['groups'][0]['gaps'][0]
        self.assertEqual(orphan['name'], 'TheTVDB #888')
        self.data['completed_at'] = 'next'
        self.assertEqual(self.post(b).status_code, 409)

    def test_translated_group_collisions_and_library_sets(self):
        self.data['gaps'] = movie_store.Rows([
            dict(tmdbId=1, name='A', recommendationSource='X', year='2002', libraries=['A', 'B']),
            dict(tmdbId=2, name='B', releaseDate='2001-08-03', libraries=['A']),
            dict(tmdbId=3, name='C', recommendationSource='Y', year='2004', libraries=['B']),
            dict(tmdbId=4, name='D', recommendationSource='X', year='2003', libraries=['A', 'B']),
        ])
        self.store['ignored_tmdb_shows'] = [99]
        q = dict(self.query('tmdb'), unknown='De X', outside='De X', seriesGroup='De X')
        page = self.post(q, sort='year', direction='asc').json
        self.assertEqual(page['seriesYears'], ['2004', '2003', '2002', '2001'])
        self.assertEqual([g['name'] for g in page['groups'][0]['gaps']], ['A', 'D', 'B'])
        self.assertEqual(page['exclusionCount'], 1)
        self.assertEqual(self.post(q, library='B').json['missingCount'], 2)
        self.assertEqual(self.post(q, library='B').json['exclusionCount'], 0)
        self.assertEqual(self.post(q, seriesYear='1998').json['groups'], [])
        self.assertEqual(self.post(q, seriesYear='2001', library='A').json['missingCount'], 1)
        self.assertEqual(self.post(q, seriesGroup='X').json['groups'], [])
        other = self.post(q, seriesPrefix='From ', seriesGroup='From Y', display='cards').json
        self.assertEqual(other['groups'][0]['gaps'][0]['name'], 'C')
