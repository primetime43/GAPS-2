import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import config_store, movie_store


class ScanCleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config_store, '_DATA_DIR', str(self.root)))
        self.scope = 'a' * 64
        self.key = 'last_scan_' + self.scope

    def test_inventory_excludes_settings_manifests_caches_and_unknown_names(self):
        expected = {
            'last_scan': 'result', self.key: 'result',
            'last_tv_scan_tmdb': 'result', 'last_tv_scan_tvdb_' + self.scope: 'result',
            'tv_completeness_results_' + self.scope: 'result',
            'last_tv_scan': 'shared_tv', 'last_tv_scan_' + self.scope: 'shared_tv',
            'tv_completeness_results': 'shared_episodes',
            'scan_history': 'history', 'scan_history_' + self.scope: 'history',
            'audio_scan_result_' + 'b' * 32: 'audio',
        }
        protected = ['last_scan_foo', 'last_scan.v1', 'last_scan.v1.mirror', 'audio_scan_profiles',
                     'scan_history.v1', 'audio_scan_result_unknown', 'last_tv_scan_xyz',
                     'tmdb_cache', 'tvdb_cache', 'tmdb_external_ids', 'schedule_run_history',
                     'ignored_movies', 'user', 'tv_completeness_exclusions']
        for key in [*expected, *protected]:
            (self.root / (key + '.json')).write_text('{}')
        before = set(self.root.iterdir())
        self.assertEqual({p.stem: k for p, k in config_store._legacy_documents(self.root)}, expected)
        self.assertEqual(set(self.root.iterdir()), before)
