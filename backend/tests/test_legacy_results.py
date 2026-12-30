import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import audio_store, config_store as store, movie_store


class LegacyResultsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, '_DATA_DIR', str(self.root)))
        self.enterContext(patch.object(store, '_cache', {}))
        self.enterContext(patch.object(store, 'exclusion_token', return_value=None))

    def legacy(self, key, value):
        path = self.root / (key + '.json')
        path.write_text(json.dumps(value), encoding='utf-8')
        return path

    def test_global_results_are_not_assigned_to_current_server(self):
        key = 'last_scan_' + 'a' * 64
        store.put(key, dict(gaps=movie_store.Rows([{'id': 42}])))
        old = self.legacy('last_scan', dict(gaps=[{'id': 1}], owned_keys=['id']))
        tv = self.legacy('last_tv_scan', dict(gaps=[{'id': 2}]))
        for _ in range(2):
            store.recover_scans()
            self.assertFalse(old.exists() or tv.exists())
            self.assertEqual(list(store.get(key)['gaps']), [{'id': 42}])
            self.assertEqual(list(store.get('last_scan')['owned_keys']), ['id'])
            self.assertEqual(list(store.get('last_scan')['gaps']), [{'id': 1}])
            self.assertEqual(list(store.get('last_tv_scan')['gaps']), [{'id': 2}])

    @expected_logs(
        'app.services.config_store',
        'Keeping legacy result tv_completeness_results.json for retry',
        cause='InvalidHistory: Invalid scan history delimiter',
    )
    def test_mixed_episode_map_keeps_newer_scan_and_rejects_truncation(self):
        key = 'tv_completeness_results'
        first, second = 'a' * 64, 'b' * 64
        store.put(key + '_' + first, dict(shows=movie_store.Rows([{'id': 42}])))
        old = self.legacy(key, {first: dict(shows=[]), second: dict(shows=[{'id': 2}])})
        raw = old.read_bytes()
        old.write_bytes(raw[:-1])
        store.recover_scans()
        self.assertTrue(old.exists())
        self.assertFalse(list((self.root / 'results').glob('*' + second + '*')))
        old.write_bytes(raw)
        store.recover_scans()
        self.assertFalse(old.exists())
        for scope, expected in ((first, 42), (second, 2)):
            self.assertEqual(list(store.get(key + '_' + scope)['shows']), [{'id': expected}])

    @expected_logs(
        'app.services.config_store',
        'Deferring manifest migration for last_scan_*',
        'Isolating unreadable scan manifest last_scan_*.v1.json',
    )
    def test_json_manifest_import_retries_and_reads_a_lone_mirror(self):
        key = 'last_scan_' + 'e' * 64
        store.put(key, dict(gaps=movie_store.Rows([{'id': 42}])))
        catalog = store.Catalog(self.root, 'results')
        saved = catalog.verify()[key]
        for damaged in (False, True):
            catalog.primary.unlink()
            catalog.mirror.unlink()
            mirror = self.legacy(key + '.v1.mirror', saved)
            if damaged:
                self.legacy(key + '.v1', saved).write_text('{')
            with patch.object(store.Catalog, 'write', side_effect=OSError('full')):
                store.recover_scans()
                self.assertTrue(mirror.exists())
                self.assertEqual(list(store.get(key)['gaps']), [{'id': 42}])
            store.recover_scans()
            self.assertFalse(list(self.root.glob('*.json')))
            self.assertEqual(catalog.verify()[key], saved)
        store.remove(key)
        self.assertIsNone(store.get(key))
        self.assertNotIn(key, catalog.verify())

    @expected_logs(
        'app.services.audio_store',
        'Keeping legacy Audio result * for retry',
        cause='ValueError: zip() argument 2 is shorter than argument 1',
    )
    def test_audio_import_requires_exact_profile_and_all_rows(self):
        pid = 'c' * 32
        profile = dict(id=pid, scope='a' * 64, kind='movies', name='Test')
        self.legacy('audio_scan_profiles', {pid: profile})
        row = dict(id='1', title='Film', library='Films', languages=['fr'], missing=['en'])
        data = dict(settings=dict(kind='movies', libraries=['Films']), rows=[row])
        old = self.legacy('audio_scan_result_' + pid, data)
        unknown = self.legacy('audio_scan_result_' + 'd' * 32, data)
        with patch.object(audio_store, '_rows', return_value=iter([])):
            store.recover_scans()
        self.assertTrue(old.exists())
        store.recover_scans()
        self.assertFalse(old.exists())
        self.assertTrue(unknown.exists())
        with audio_store.read(store.get('audio_scan_profiles')[pid]) as (meta, rows):
            self.assertEqual(list(rows), [row])
            self.assertEqual(meta['codes'], ['en', 'fr'])
