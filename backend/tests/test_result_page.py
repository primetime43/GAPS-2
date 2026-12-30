import gzip
import unittest

from flask import Flask

from app.api_json import result_page


class ResultPageTests(unittest.TestCase):
    def test_compression_preserves_json_and_negotiates_per_request(self):
        app = Flask(__name__)
        page = {'rows': ['Épisode'] * 4000}
        with app.test_request_context('/'):
            plain = result_page(page)
            self.assertIn('Accept-Encoding', plain.vary)
            self.assertEqual(plain.get_json(), page)
        with app.test_request_context('/', headers={'Accept-Encoding': 'gzip;q=0, *;q=1'}):
            self.assertEqual(result_page(page).get_data(), plain.get_data())
        with app.test_request_context('/', headers={'Accept-Encoding': 'gzip'}):
            response = result_page(page)
            self.assertIn('Accept-Encoding', response.vary)
            self.assertEqual(response.headers['Content-Encoding'], 'gzip')
            self.assertLess(response.content_length, plain.content_length)
            self.assertEqual(gzip.decompress(response.get_data()), plain.get_data())
            for value in ('small', 'x' * (2 * 1024 * 1024)):
                self.assertNotIn('Content-Encoding', result_page({'title': value}).headers)
