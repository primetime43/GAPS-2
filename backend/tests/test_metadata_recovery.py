import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .expected_logs import expected_logs
else:
    from expected_logs import expected_logs

from app.services import config_store
from app.services.metadata_store import Catalog, DamagedCatalog


class MetadataRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Catalog(self.root, 'results')
        self.original = {'last_scan': {'id': 'before'}, 'last_tv_scan': {'id': 'other'}}
        self.store.write(self.original)

    def test_replica_abort_rolls_back_both_catalogs(self):
        with closing(sqlite3.connect(self.store.mirror)) as db:
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON documents BEGIN SELECT raise(ABORT,'full'); END")
        with self.assertRaises(OSError):
            self.store.write({'last_scan': {'id': 'after'}})
        self.assertEqual(self.original, self.store.verify())

    @unittest.skipUnless(hasattr(signal, 'SIGKILL'), 'POSIX process interruption')
    def test_kill_during_first_or_subsequent_publication_and_after_commit(self):
        script = """
import os, signal, sys
from app.services.metadata_store import Catalog
store = Catalog(sys.argv[1], sys.argv[2])
connect = store._connect
def trace(statement):
    if 'INSERT OR REPLACE INTO replica.documents' in statement:
        os.kill(os.getpid(), signal.SIGKILL)
def instrument(path):
    db = connect(path)
    db.set_trace_callback(trace)
    return db
if sys.argv[3] == 'during':
    store._connect = instrument
store.write({'last_scan': {'id': 'after'}})
if sys.argv[3] == 'after':
    os.kill(os.getpid(), signal.SIGKILL)
"""
        for section, phase in [('history', 'during'), ('results', 'during'), ('results', 'after')]:
            proc = subprocess.run([sys.executable, '-B', '-c', script, str(self.root), section, phase],
                                  env={**os.environ, 'PYTHONPATH': str(Path(config_store.__file__).parents[2])},
                                  timeout=15)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
            catalog = Catalog(self.root, section)
            if section == 'history':
                self.assertIsNone(catalog.verify(startup=True))
                catalog.write(self.original)
            expected = dict(self.original)
            if phase == 'after':
                expected['last_scan'] = {'id': 'after'}
            self.assertEqual(expected, catalog.verify(startup=True))

    @expected_logs(
        'app.services.metadata_store',
        'Restored metadata.sqlite3 from its verified peer',
        'Restored metadata.mirror.sqlite3 from its verified peer',
    )
    def test_checksum_damage_and_truncated_peer_preserve_other_documents(self):
        with closing(sqlite3.connect(self.store.primary)) as db, db:
            db.execute("UPDATE documents SET data='{}' WHERE name='last_scan'")
        self.assertEqual(self.original, self.store.read())
        self.store.mirror.write_bytes(b'')
        self.store.write({'last_scan': None})
        self.assertEqual({'last_tv_scan': {'id': 'other'}}, self.store.verify())

    @expected_logs(
        'app.services.metadata_store',
        'No valid results catalog. Isolated damaged files. Restore from backup.',
        level='ERROR',
    )
    def test_both_corrupt_quarantined_only_on_startup(self):
        for path in (self.store.primary, self.store.mirror):
            path.write_bytes(b'corrupt')
        with self.assertRaises(DamagedCatalog):
            self.store.write(self.original)
        with patch.object(config_store, '_DATA_DIR', str(self.root)), patch.object(config_store, '_cache', {}):
            config_store.recover_scans()
        self.assertEqual([b'corrupt'] * 2, [p.read_bytes() for p in self.root.rglob('*.damaged')])
        self.store.write(self.original)
        self.assertEqual(self.store.verify(), self.original)

    def test_do_not_quarantine_newer_version_io_errors_or_conflicts(self):
        with patch.object(self.store, '_connect', side_effect=sqlite3.OperationalError('locked')):
            with self.assertRaises(OSError):
                self.store.verify(startup=True)
        with closing(sqlite3.connect(self.store.mirror)) as db, db:
            db.execute('PRAGMA user_version=9')
        with self.assertRaises(OSError):
            self.store.verify(startup=True)
        with closing(sqlite3.connect(self.store.mirror)) as db, db:
            db.execute('PRAGMA user_version=1')
            db.execute("DELETE FROM documents WHERE name='last_scan'")
        with self.assertRaises(DamagedCatalog):
            self.store.verify(startup=True)
        self.assertFalse(list(self.root.rglob('*.damaged')))
        self.assertEqual(self.store.read(), self.original)
