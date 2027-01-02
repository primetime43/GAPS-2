import csv
import io
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from flask import Flask

from app.blueprints import tv_completeness as routes
from app.services import config_store, movie_store
from app.services.tv_completeness import RESULTS_KEY, TvCompletenessService


class EpisodePagesTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(routes.tv_completeness_bp, url_prefix='/episodes')
        app.tv_completeness_service = TvCompletenessService(None)
        self.client = app.test_client()
        self.enterContext(patch.object(routes, '_connection', return_value=('plex', None, {})))
        self.scope = self.enterContext(patch.object(routes, 'server_scope', return_value='demo'))
        episodes = [dict(number=i, owned=i == 1, name=f'Ep {i}', airDate='2000-01-01') for i in (1, 2)]
        seasons = [dict(number=i, episodes=episodes, missingCount=1, wholeSeason=False) for i in (0, 1)]
        rows = [dict(tmdbId=i, name=f'Show {i}', year=2000+i%2, library='TV', seasons=seasons,
                     missingEpisodeCount=2, affectedSeasonCount=2) for i in range(1, 102)]
        rows.append(dict(rows[0], library='More'))
        self.result = dict(completedAt='now', libraries=['TV', 'More'], shows=movie_store.Rows(rows),
                           includesOwnedEpisodes=True, incompleteCount=101, uncheckedDetails=['Failed'])
        store = {RESULTS_KEY + '_demo': self.result}
        self.enterContext(patch.object(config_store, 'get', store.get))
        self.enterContext(patch.object(config_store, '_cache', {}))
        self.enterContext(patch.object(config_store, '_episode_views', {}))
        self.write = self.enterContext(patch.object(config_store, '_encrypt_and_write'))
        self.url = '/episodes?paged=true'

    def window(self, params=''):
        return self.client.get(self.url + params).json['window']

    def test_inline_episodes_match_lazy_detail_with_filters(self):
        for view in ('all', 'missing', 'owned'):
            params = '&view=' + view + '&sort=name&descending=true'
            direct = self.window(params + '&inline=true')
            lazy = self.window(params)
            self.assertEqual(direct['total'], lazy['total'])
            self.assertEqual([s['position'] for s in direct['shows']], [s['position'] for s in lazy['shows']])
            first = direct['shows'][0]
            self.assertEqual([s['number'] for s in first['seasons']], [1])
            detail = self.client.get(self.url + params + '&detail=' + str(first['position']) + '&season=1')
            self.assertEqual(first['seasons'][0]['episodes'], detail.json['episodes'])

    def test_publication_during_first_read_only_retries_unpinned_status_once(self):
        service = self.client.application.tv_completeness_service
        old = service.snapshot('demo')
        new = (old[0], dict(old[1], completedAt='new'), old[2])
        with patch.object(service, 'snapshot', side_effect=[old, new, new, new]):
            self.assertEqual(self.window('&page=1')['snapshotId'], routes.episode_pages.version('demo', *new[1:]))
        with patch.object(service, 'snapshot', side_effect=[old, new, new, old]):
            self.assertEqual(self.client.get(self.url).status_code, 409)
        token = routes.episode_pages.version('demo', *old[1:])
        for suffix in ('&snapshotId=' + token, '&page=2', '&format=csv', '&detail=1', '&details=1'):
            with patch.object(service, 'snapshot', side_effect=[old, new]):
                self.assertEqual(self.client.get(self.url + suffix).status_code, 409, suffix)

    def test_windows_and_details(self):
        self.assertEqual(len(self.client.get('/episodes').json['result']['shows']), 102)
        page = self.window('&sort=name')
        self.assertEqual(page['counts'], dict(all=204, owned=102, missing=102))
        self.assertEqual(page['shows'][2]['name'], 'Show 2')
        self.assertEqual(len(page['shows']), 50)
        self.assertEqual(len(self.window('&display=cards')['shows']), 60)
        self.assertEqual(len(self.window('&page=3')['shows']), 2)
        self.assertEqual(self.window('&specials=true')['counts']['missing'], 204)
        self.assertEqual(self.window('&library=More&year=2001')['total'], 1)
        self.assertEqual(self.window('&search=Show%20101')['total'], 1)
        self.assertEqual(page['shows'][0]['seasons'], [])
        self.assertEqual(self.client.get(self.url + '&detail=1').json['seasons'][0]['visible'], 1)
        episode = self.client.get(self.url + '&detail=1&season=1&view=owned').json['episodes'][0]
        self.assertTrue(episode['owned'])
        self.assertEqual(self.client.get(self.url + '&issues=true').json['details'], ['Failed'])
        self.assertEqual(self.client.get(self.url + '&page=-1').status_code, 400)

    def test_export_whole_filter(self):
        with self.client.get(self.url + '&page=2&format=csv&year=2001') as res:
            rows = list(csv.DictReader(io.StringIO(res.data.decode('utf-8-sig'))))
            self.assertEqual(len(rows), 52)
            self.assertEqual(rows[-1]['Episode'], 'S01E02')
        with self.client.get(self.url + '&format=xlsx&view=all') as res:
            with ZipFile(io.BytesIO(res.data)) as book:
                self.assertEqual(book.read('xl/worksheets/sheet1.xml').count(b'<row '), 205)

    def test_rules_and_expiry(self):
        page = self.window()
        self.assertEqual(set(page['shows'][0]['shared']), {'TV', 'More'})
        old = '&snapshotId=' + page['snapshotId']
        change = dict(tmdbId=1, season=1, episode=2, exclude=True)
        url = '/episodes/exclusions?paged=true'
        res = self.client.put(url + old, json=change)
        self.assertEqual(res.json['window']['total'], 100)
        self.assertEqual(self.client.put(url + old, json=change).status_code, 409)
        self.assertEqual(self.client.get(self.url + old).status_code, 409)
        rules = self.window('&excluded=true&exlibrary=More')
        self.assertEqual(rules['total'], 1)
        self.assertEqual(rules['counts']['missing'], 100)
        token = '&snapshotId=' + rules['snapshotId']
        self.result['completedAt'] = 'next'
        self.assertEqual(self.client.put(url + token, json=dict(change, exclude=False)).status_code, 409)
        self.scope.return_value = 'elsewhere'
        self.assertEqual(self.client.get(self.url + token).status_code, 409)

    def test_special_rules_and_full_season_restore(self):
        def change(season, episode, exclude):
            url = '/episodes/exclusions?paged=true&snapshotId=' + self.window()['snapshotId']
            response = self.client.put(url, json=dict(tmdbId=1, season=season, episode=episode,
                                                      exclude=exclude))
            self.assertEqual(response.status_code, 200)
        change(0, None, True)
        self.assertEqual(self.window('&excluded=true')['total'], 0)
        self.assertEqual(self.window('&excluded=true&exspecials=true')['total'], 1)
        change(1, None, True)
        self.assertEqual(self.window()['total'], 100)
        self.assertEqual(self.window('&excluded=true')['exclusionCount'], 2)
        with self.client.get(self.url + '&excluded=true&format=csv') as res:
            rules = list(csv.DictReader(io.StringIO(res.data.decode('utf-8-sig'))))
            self.assertEqual([(r['Scope'], r['Season']) for r in rules], [('Season', '1')])
        change(1, None, False)
        self.assertEqual(self.window()['total'], 102)
        change(None, None, True)
        self.assertTrue(self.window('&excluded=true')['shows'][0]['exclusion']['wholeShow'])
        change(None, None, False)
        change(0, None, False)
        self.assertEqual(self.window()['exclusionCount'], 0)

    def test_batch_is_bounded_and_matches_individual_seasons(self):
        for args in ('', '&specials=true&view=owned', '&view=all'):
            batch = self.client.get(self.url + args + '&details=102,1,5').json['details']
            for pos in ('102', '1', '5'):
                row = self.client.get(self.url + args + '&detail=' + pos).json
                self.assertEqual(batch[pos], row['seasons'])
        for bad in ('1,1', '0', '1,a', '', '1,2,3,4,5,6,7,8,9,10,11'):
            self.assertEqual(self.client.get(self.url + '&details=' + bad).status_code, 400)
        self.assertEqual(self.client.get(self.url + '&details=1,103').status_code, 409)

    def test_rule_snapshots_and_failure(self):
        first = config_store.episode_rules('demo')
        rule = dict(tmdbId=1, name='Show 1', season=1, episode=2)
        self.assertTrue(config_store.update_episode_rule('demo', first, '1/1/2', rule))
        self.assertFalse(first)
        rules = config_store.episode_rules('demo')
        self.assertIs(config_store.episode_rules('demo'), rules)
        with self.assertRaises(TypeError):
            rules['1/1/2']['name'] = 'Changed'
        self.assertFalse(config_store.update_episode_rule('demo', first, '1/1/2', None))
        self.write.side_effect = OSError('full')
        with self.assertRaises(OSError):
            config_store.update_episode_rule('demo', rules, '1/1/2', None)
        self.assertIs(config_store.episode_rules('demo'), rules)
        self.assertNotIn('1/1/2', config_store.episode_rules('other'))

    def test_interleaved_rules_across_batches(self):
        rules = {}
        for episode in (2, 1):
            for i in range(130, 0, -1):
                rules[f'{i}/1/{episode}'] = dict(tmdbId=i, name=f'Show {i}', season=1, episode=episode)
        config_store._cache['tv_completeness_exclusions'] = {'demo': rules}
        window = self.window('&excluded=true')
        self.assertEqual(window['total'], 130)
        self.assertEqual(window['exclusionCount'], 260)
        self.assertEqual(window['shows'][0]['position'], 130)
        self.assertEqual(window['shows'][0]['shared'], ['TV', 'More'])
        self.assertEqual(self.window('&excluded=true&exlibrary=More')['total'], 1)
        batch = self.client.get(self.url + '&excluded=true&details=1,129,130').json['details']
        self.assertEqual(batch['130'][0]['visible'], 2)
        row = self.client.get(self.url + '&excluded=true&detail=130&season=1').json
        self.assertEqual([e['name'] for e in row['episodes']], ['Ep 1', 'Ep 2'])
