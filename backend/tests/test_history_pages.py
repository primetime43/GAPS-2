import csv
import io
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from flask import Flask

from app.blueprints.scan_history import scan_history_bp
from app.services import history_export, movie_store, scan_history
from app.services.media_servers import scan_scope


class HistoryPagesTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(scan_history_bp, url_prefix='/history')
        self.client = app.test_client()
        self.entries = [
            dict(id=str(i), status='success', timestamp='2026-03-01T10:20:30Z',
                 mediaType='tv' if i % 2 else 'movie', provider='tmdb',
                 gaps=movie_store.Rows([dict(tmdbId=i, name=f'Movie {i}')]))
            for i in range(25)
        ]
        self.enterContext(patch.object(scan_history, '_load_raw', return_value=self.entries))

    def test_filter_before_page_without_decoding_gaps(self):
        with patch.object(movie_store.Rows, '__iter__', side_effect=AssertionError):
            data = self.client.get('/history?mediaType=tv&page=99').json
            self.assertEqual((data['total'], data['page'], data['pageSize']), (12, 2, 10))
            self.assertEqual([r['id'] for r in data['history']], ['21', '23'])
            self.assertNotIn('gaps', data['history'][0])
            old = self.client.get('/history?mediaType=tv&limit=1').json
            self.assertEqual(len(old['history']), 1)
            self.assertEqual((old['lastMovie']['id'], old['lastTv']['id']), ('0', '1'))

    def test_new_publication_returns_first_page_instead_of_mixing_results(self):
        token = self.client.get('/history?page=1').json['snapshotId']
        path = '/history?page=3&snapshotId=' + token
        self.assertEqual(self.client.get(path).json['page'], 3)
        self.entries.pop(0)
        data = self.client.get(path).json
        self.assertEqual(data['page'], 1)
        self.assertNotEqual(data['snapshotId'], token)
        self.entries.clear()
        data = self.client.get(path).json
        self.assertEqual((data['page'], data['total'], data['history']), (1, 0, []))

    def test_identical_summaries_on_another_server_restart_pagination(self):
        first = self.client.get('/history?page=2').json
        token = scan_scope.set('b' * 64)
        try:
            data = self.client.get('/history?page=2&snapshotId=' + first['snapshotId']).json
            self.assertEqual(data['page'], 1)
            self.assertNotEqual(data['snapshotId'], first['snapshotId'])
        finally:
            scan_scope.reset(token)

    def test_invalid_queries_and_missing_records(self):
        for query in ('page=0', 'page=1&page=2', 'pageSize=51', 'pageSize=-1', 'page=abc',
                      'page=1&mediaType=all', 'snapshotId=bad', 'page=1&limit=3'):
            self.assertEqual(self.client.get('/history?' + query).status_code, 400, query)
        for query in ('format=xls', 'format=csv&language=de', 'format=csv&format=xlsx'):
            self.assertEqual(self.client.get('/history/1?' + query).status_code, 400)
        self.assertEqual(self.client.get('/history/unknown?format=csv').status_code, 404)
        self.entries[0]['status'] = 'partial'
        self.assertEqual(self.client.get('/history/0?format=csv').status_code, 409)
        self.assertEqual(self.client.get('/history/0').json['gaps'][0]['tmdbId'], 0)

    def test_csv_localization_and_order_across_batches(self):
        self.entries[1]['gaps'] = movie_store.Rows(
            dict(name='Été, "A"\r\nB', tmdbId=i, tvdbId=99, recommendationSource='Owned', year=2020)
            for i in range(1001))
        with self.client.get('/history/1?format=csv&language=fr') as response:
            rows = list(csv.reader(io.StringIO(response.data.decode('utf-8-sig'), newline='')))
            self.assertIn('tv-scan-2026-03-01T10-20-30.csv', response.headers['Content-Disposition'])
        self.assertEqual(rows[0], ['Group', 'Title', 'Year', 'ID', 'Owned'])
        self.assertEqual(rows[11], ['Recommandé à partir de Owned', 'Été, "A"\r\nB', '2020', '10', 'No'])
        self.assertEqual([int(row[3]) for row in rows[1:]], list(range(1001)))

    def test_xlsx_tvdb_strings_ids_and_no_formula(self):
        self.entries[1].update(provider='tvdb', gaps=[
            dict(name='=A2 & <a>', tmdbId=88, tvdbId=10, franchiseName='La série', owned=True)])
        with self.client.get('/history/1?format=xlsx') as response:
            with ZipFile(io.BytesIO(response.data)) as archive:
                self.assertIsNone(archive.testzip())
                sheet = ElementTree.fromstring(archive.read('xl/worksheets/sheet1.xml'))
                rows = sheet.findall('.//{*}row')
                self.assertEqual(len(rows), 2)
                self.assertEqual([''.join(cell.itertext()) for cell in rows[1]],
                                 ['La série', '=A2 & <a>', '', '10', 'Yes'])
                self.assertIsNone(sheet.find('.//{*}f'))
        self.assertIn("'=A2", self.client.get('/history/1?format=csv').data.decode())

    def test_xlsx_sheet_rollover_preserves_all_rows(self):
        self.entries[0]['gaps'] = [dict(name=str(i), tmdbId=i) for i in range(1001)]
        for limit, value, expected in (('_SHEET_ROWS', 501, [501, 500]), ('_SHEET_BYTES', 1, [500, 500, 1])):
            with patch('app.services.history_export.' + limit, value):
                with self.client.get('/history/0?format=xlsx') as response:
                    with ZipFile(io.BytesIO(response.data)) as archive:
                        workbook = ElementTree.fromstring(archive.read('xl/workbook.xml'))
                        self.assertEqual(len(workbook.findall('.//{*}sheet')), len(expected))
                        ids = []
                        for i, size in enumerate(expected, 1):
                            xml = archive.read(f'xl/worksheets/sheet{i}.xml')
                            rows = ElementTree.fromstring(xml).findall('.//{*}row')
                            self.assertEqual(len(rows), size + 1)
                            ids.extend(int(row[3][0].text) for row in rows[1:])
                        self.assertEqual(ids, list(range(1001)))

    def test_close_interrupted_export_stops_reading(self):
        consumed = []

        def records():
            for i in range(10000):
                consumed.append(i)
                yield dict(name='Movie', tmdbId=i)

        self.entries[0]['gaps'] = records()
        with self.client.get('/history/0?format=csv', buffered=False) as response:
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(consumed), movie_store.BATCH)

    def test_long_rows_flush_before_the_batch_limit_without_changing_content(self):
        titles = ['é' * 20000 + str(i) for i in range(25)]
        chunks = list(history_export.csv_rows(['Title'], ([title] for title in titles)))
        self.assertGreater(len(chunks), 1)
        data = b''.join(chunks).decode('utf-8-sig')
        self.assertEqual(list(csv.reader(io.StringIO(data))), [['Title']] + [[title] for title in titles])
        with history_export.export_file(['Title'], ([t] for t in titles), 'xlsx', 'Gaps') as result:
            with ZipFile(result) as book:
                sheet = ElementTree.fromstring(book.read('xl/worksheets/sheet1.xml'))
                self.assertEqual([x.text for x in sheet.findall('.//{*}t')], ['Title'] + titles)

    def test_empty_filtered_exports_have_usable_headers(self):
        with history_export.export_file(['Title'], iter(()), 'csv', 'Gaps') as result:
            self.assertEqual(result.read().decode('utf-8-sig'), 'Title\r\n')
        with history_export.export_file(['Title'], iter(()), 'xlsx', 'Gaps') as result:
            with ZipFile(result) as book:
                self.assertIn(b'>Title<', book.read('xl/worksheets/sheet1.xml'))

    def test_standard_exports_match_generic_cells_and_formula_protection(self):
        rows = [('Saga', 'Titre', '2026', 123, 'No'),
                ('  =SUM(A1)', '\t+Title', '-42', 1, 'Yes'),
                ('@test', '<&>\r\x01', '', 2, 'No')]
        data = b''.join(history_export.csv_rows(history_export._COLUMNS, rows))
        xml = [history_export._row(i, row) for i, row in enumerate(rows, 2)]
        with patch.object(history_export, '_standard_row', return_value=False):
            self.assertEqual(data, b''.join(history_export.csv_rows(history_export._COLUMNS, rows)))
            self.assertEqual(xml, [history_export._row(i, row) for i, row in enumerate(rows, 2)])

    def test_formula_after_whitespace_and_embedded_bom(self):
        for prefix in ('', ' ', '\t', '\ufeff', ' \ufeff', '\u00a0', '\ufeff \ufeff'):
            for op in '=+-@':
                text = prefix + op + '42'
                for row in [('Saga', text, '2020', 1, 'No'), ('Saga', text)]:
                    columns = history_export._COLUMNS[:len(row)]
                    payload = b''.join(history_export.csv_rows(columns, [row]))
                    actual = list(csv.reader(io.StringIO(payload.decode('utf-8-sig'))))[1]
                    self.assertEqual(actual[1], "'" + text)

    def test_failed_filtered_export_closes_temporary_file(self):
        def broken():
            yield ['Title']
            raise OSError('disk full')

        output = io.BytesIO()
        with patch.object(history_export, 'SpooledTemporaryFile', return_value=output):
            with self.assertRaises(OSError):
                history_export.export_file(['Title'], broken(), 'csv', 'Gaps')
        self.assertTrue(output.closed)
