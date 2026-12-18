import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from flask import Flask

from app.frontend import serve_frontend


class FrontendAssetTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dist = Path(directory.name)
        self.asset = 'main-ABCD1234.js'
        self.source = b'console.log("fixture");' * 100
        (self.dist / self.asset).write_bytes(self.source)
        (self.dist / f'{self.asset}.gz').write_bytes(gzip.compress(self.source))
        (self.dist / 'index.html').write_text('<app-root></app-root>', encoding='utf-8')
        app = Flask(__name__)

        @app.get('/<path:path>')
        def frontend(path):
            return serve_frontend(directory.name, path)

        self.client = app.test_client()

    def test_gzip_and_identity_variants_use_the_same_type_and_separate_cache_entries(self):
        with self.client.get(f'/{self.asset}', headers={'Accept-Encoding': 'gzip'}) as gzip_response:
            self.assertEqual(gzip_response.headers['Content-Encoding'], 'gzip')
            self.assertEqual(gzip.decompress(gzip_response.data), self.source)
            with self.client.get(f'/{self.asset}', headers={
                'Accept-Encoding': 'gzip;q=0', 'If-None-Match': gzip_response.headers['ETag'],
            }) as plain_response:
                self.assertEqual(plain_response.status_code, 200)
                self.assertNotIn('Content-Encoding', plain_response.headers)
                self.assertEqual(plain_response.data, self.source)
                self.assertEqual(gzip_response.mimetype, plain_response.mimetype)
                for response in (gzip_response, plain_response):
                    self.assertIn('Accept-Encoding', response.vary)
                    self.assertTrue(response.cache_control.immutable)

    def test_index_and_missing_precompressed_assets_keep_working(self):
        (self.dist / f'{self.asset}.gz').unlink()
        with self.client.get(f'/{self.asset}', headers={'Accept-Encoding': 'gzip'}) as response:
            self.assertNotIn('Content-Encoding', response.headers)
            self.assertEqual(response.data, self.source)
        with self.client.get('/recommended') as response:
            self.assertEqual(response.data, b'<app-root></app-root>')
            self.assertTrue(response.cache_control.no_cache)
            self.assertFalse(response.cache_control.immutable)
