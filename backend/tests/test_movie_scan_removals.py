import unittest
from unittest.mock import Mock, patch

from app.services.scan_progress import ScanProgressTracker
from app.services.tmdb_service import TmdbService


class MovieScanRemovalTests(unittest.TestCase):
    def setUp(self):
        self.service = TmdbService.__new__(TmdbService)
        self.service._image_base_url = ''
        with patch('app.services.scan_progress.config_store.get', return_value=None):
            self.service._scan = ScanProgressTracker(extra_fields={}, seed_key='last_scan')
        self.service.resolve_tmdb_id = Mock(side_effect=lambda key, tmdb_id, *args: tmdb_id)
        self.service._get_collection_id = Mock(side_effect=lambda key, movie_id: 11 if movie_id < 3 else 12)
        self.service._get_collection = Mock(side_effect=lambda key, collection_id: {
            'name': 'First collection' if collection_id == 11 else 'Second collection',
            'parts': [{'id': i, 'title': f'Movie {i}', 'release_date': '2020-01-01'}
                      for i in ([1, 2] if collection_id == 11 else [3, 4])],
        })
        self.service._save_collection_cache = Mock()
        self.prior = {
            'rating_filter_complete': True, 'ownership_reconciled': True,
            'release_filter_complete': True, 'library_provenance_complete': True,
            'tmdb_lookup_complete': True,
            'libraries': ['Movies'],
            'owned_keys': ['tmdb:1', 'tmdb:3'],
            'gaps': [
                {'tmdbId': 2, 'collectionName': 'First collection', 'year': '2020', 'owned': False, 'libraries': ['Movies']},
                {'tmdbId': 4, 'collectionName': 'Second collection', 'year': '2020', 'owned': False, 'libraries': ['Movies']},
            ],
        }

    def scan(self, current_ids):
        with (
            patch('app.services.tmdb_service.config_store.get', return_value=self.prior),
            patch('app.services.tmdb_service.threading.Thread') as worker,
        ):
            incremental = self.service.start_scan(
                'key', [{'tmdbId': i, 'libraries': ['Movies']} for i in current_ids], set(current_ids),
                show_existing=False, library_names=['Movies'], incremental=True,
            )
        job = worker.call_args.kwargs
        with (
            patch('app.services.tmdb_service.config_store.put') as put,
            patch('app.services.tmdb_service.scan_history.record'),
        ):
            job['target'](*job['args'])
        self.assertEqual(self.service.scan_progress['status'], 'done')
        saved = put.call_args.args[1]
        self.assertTrue(saved['ownership_reconciled'])
        self.assertEqual(self.service.scan_progress['gaps'], saved['gaps'])
        return incremental, [gap['tmdbId'] for gap in saved['gaps']]

    def test_removing_the_last_owned_movie_drops_only_its_collection(self):
        self.assertEqual(self.scan([3]), (False, [4]))
        self.service._get_collection.assert_called_once_with('key', 12)

    def test_removed_movie_becomes_a_gap_if_another_member_is_owned(self):
        self.prior['owned_keys'].append('tmdb:2')
        self.assertEqual(self.scan([2, 3]), (False, [1, 4]))

    def test_removing_an_idless_movie_also_rebuilds_collection_ownership(self):
        self.prior['owned_keys'][0] = 'ty:movie 1|2020'
        self.assertEqual(self.scan([3]), (False, [4]))

    def test_empty_library_clears_saved_gaps(self):
        self.assertEqual(self.scan([]), (False, []))
        self.service._get_collection.assert_not_called()

    def test_rebuilds_a_stale_prior_saved_before_the_fix(self):
        self.prior.pop('ownership_reconciled')
        self.prior['owned_keys'] = ['tmdb:3']
        self.assertEqual(self.scan([3]), (False, [4]))

    def test_adding_a_movie_still_uses_the_incremental_path(self):
        self.assertEqual(self.scan([1, 3, 4]), (True, [2]))
        self.service._get_collection.assert_called_once_with('key', 12)
