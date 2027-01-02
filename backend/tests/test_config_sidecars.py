import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from cryptography.fernet import Fernet

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import config_store
from app.services.media_servers import scan_scope


class ConfigSidecarTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config_file = self.folder / 'config.enc'
        self.key_file = self.folder / '.config.key'
        for name, value in (
            ('_DATA_DIR', folder.name),
            ('_CONFIG_FILE', str(self.config_file)),
            ('_KEY_FILE', str(self.key_file)),
            ('_fernet', Fernet(Fernet.generate_key())),
            ('_allow_legacy_migration', False),
            ('_cache', None),
        ):
            patcher = patch.object(config_store, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @expected_logs(
        'app.services.config_store',
        'Failed to write sidecar */scan_history.json: disk full',
        "Could not finish migrating 'scan_history': disk full",
    )
    def test_failed_migration_keeps_the_original_for_retry(self):
        history = [{'id': 'saved-scan'}]
        config_store.save({'scan_history': history, 'preferences': {'language': 'en'}})
        replace = config_store.os.replace

        def fail_sidecar(source, target):
            if str(target).endswith('scan_history.json'):
                raise OSError('disk full')
            return replace(source, target)

        with patch.object(config_store.os, 'replace', side_effect=fail_sidecar):
            self.assertEqual(config_store.get('scan_history'), history)
            self.assertEqual(config_store.load().get('scan_history'), history)
        self.assertEqual(config_store.get('scan_history'), history)
        self.assertNotIn('scan_history', config_store.load())
        self.assertEqual(config_store.load()['preferences'], {'language': 'en'})
        self.assertEqual(json.loads((self.folder / 'scan_history.json').read_text()), history)

    @expected_logs('app.services.config_store', 'Failed to write sidecar */last_scan.json: disk full')
    def test_failed_save_is_reported_and_preserves_previous_results(self):
        config_store.put('last_scan', {'gaps': [1]})
        with patch.object(config_store.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                config_store.put('last_scan', {'gaps': [2]})
        self.assertEqual(config_store.get('last_scan'), {'gaps': [1]})

    def test_concurrent_writes_leave_a_complete_file(self):
        values = [{'scan': i, 'gaps': list(range(1000))} for i in range(20)]
        with self.assertNoLogs(config_store.logger, level='WARNING'), ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda value: config_store.put('last_scan', value), values))
        self.assertIn(config_store.get('last_scan'), values)
        self.assertFalse(list(self.folder.glob('*.tmp')))

    def test_active_accounts_have_separate_scan_history_and_exclusions(self):
        config_store.put('scan_history', [{'id': 'legacy'}])
        token = scan_scope.set('1' * 64)
        try:
            self.assertIsNone(config_store.get('scan_history'))
            config_store.put('scan_history', [{'id': 'first'}])
            config_store.put('ignored_movies', [1])
        finally:
            scan_scope.reset(token)

        token = scan_scope.set('2' * 64)
        try:
            self.assertIsNone(config_store.get('scan_history'))
            self.assertIsNone(config_store.get('ignored_movies'))
            config_store.put('scan_history', [{'id': 'second'}])
        finally:
            scan_scope.reset(token)

        token = scan_scope.set('1' * 64)
        try:
            self.assertEqual(config_store.get('scan_history'), [{'id': 'first'}])
            self.assertEqual(config_store.get('ignored_movies'), [1])
        finally:
            scan_scope.reset(token)

    def test_can_read_the_encryption_key_from_an_external_file(self):
        key = Fernet.generate_key()
        file = self.folder / 'secret'
        file.write_bytes(key + b'\n')
        env = {'GAPS2_CONFIG_KEY_FILE': str(file)}
        with patch.dict(config_store.os.environ, env, clear=True):
            self.assertEqual(config_store._resolve_key()[0], key)
        with patch.dict(config_store.os.environ, env | {'GAPS2_CONFIG_KEY': key.decode()}, clear=True):
            self.assertEqual(config_store._resolve_key()[0], key)

    def test_failed_decryption_blocks_writes_until_correct_key_is_restored(self):
        original = config_store._fernet.encrypt(b'{"preferences": {"language": "fr"}}')
        self.config_file.write_bytes(original)
        wrong_key = Fernet(Fernet.generate_key())
        for allow_legacy in (False, True):  # local key and explicit key
            with self.subTest(allow_legacy=allow_legacy), patch.multiple(
                config_store, _fernet=wrong_key, _allow_legacy_migration=allow_legacy, _cache=None
            ):
                for write in (
                    lambda: config_store.put('preferences', {'language': 'en'}),
                    lambda: config_store.save({}),
                    lambda: config_store.remove('preferences'),
                ):
                    with self.assertRaisesRegex(RuntimeError, 'cannot decrypt'):
                        write()
                    self.assertEqual(self.config_file.read_bytes(), original)
        self.assertEqual(config_store.load(), {'preferences': {'language': 'fr'}})

    def test_missing_key_does_not_generate_a_replacement_for_unreadable_config(self):
        original = config_store._fernet.encrypt(b'{}')
        self.config_file.write_bytes(original)
        with patch.dict(config_store.os.environ, {}, clear=True):
            key, allow_legacy = config_store._resolve_key()
        self.assertIsNone(key)
        with patch.multiple(config_store, _fernet=None, _allow_legacy_migration=allow_legacy):
            with self.assertRaisesRegex(RuntimeError, 'cannot decrypt'):
                config_store.put('preferences', {})
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.config_file.read_bytes(), original)

    def test_inaccessible_key_is_preserved(self):
        self.key_file.write_bytes(b'existing key')
        with patch.dict(config_store.os.environ, {}, clear=True), patch(
            'app.services.config_store.open', side_effect=PermissionError
        ) as open_file:
            with self.assertRaisesRegex(RuntimeError, 'Could not read.*config.key'):
                config_store._resolve_key()
        open_file.assert_called_once_with(str(self.key_file), 'rb')
        self.assertEqual(self.key_file.read_bytes(), b'existing key')

    def test_unreadable_config_blocks_writes(self):
        self.config_file.write_bytes(b'existing config')
        with patch('app.services.config_store.open', side_effect=PermissionError) as open_file:
            with self.assertRaisesRegex(RuntimeError, 'Could not read.*config.enc'):
                config_store.put('preferences', {})
        open_file.assert_called_once_with(str(self.config_file), 'rb')
        self.assertEqual(self.config_file.read_bytes(), b'existing config')

    def test_corrupted_config_blocks_writes(self):
        for contents in (b'invalid ciphertext', config_store._fernet.encrypt(b'['),
                         config_store._fernet.encrypt(b'[]')):
            with self.subTest(contents=contents), patch.object(config_store, '_cache', None):
                self.config_file.write_bytes(contents)
                with self.assertRaises(RuntimeError):
                    config_store.put('preferences', {})
                self.assertEqual(self.config_file.read_bytes(), contents)

    def test_fresh_install_creates_a_key_and_saves_settings(self):
        with patch.multiple(config_store, _fernet=None, _allow_legacy_migration=True):
            self.assertEqual(config_store.load(), {})
            config_store.put('preferences', {'language': 'fr'})
        fernet = Fernet(self.key_file.read_bytes())
        self.assertEqual(json.loads(fernet.decrypt(self.config_file.read_bytes())),
                         {'preferences': {'language': 'fr'}})

    def test_valid_legacy_config_migrates_without_an_existing_keyfile(self):
        original = config_store._legacy_fernet.encrypt(b'{"preferences": {"language": "fr"}}')
        self.config_file.write_bytes(original)
        with patch.multiple(config_store, _fernet=None, _allow_legacy_migration=True):
            self.assertEqual(config_store.load(), {'preferences': {'language': 'fr'}})
        fernet = Fernet(self.key_file.read_bytes())
        self.assertEqual(json.loads(fernet.decrypt(self.config_file.read_bytes())),
                         {'preferences': {'language': 'fr'}})
