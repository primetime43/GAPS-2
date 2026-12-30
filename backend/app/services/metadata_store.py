"""Small SQLite catalogs. The caller serializes access with the sidecar lock.

Both files live together on local storage. SQLite's multi-database rollback
journal commits the catalog and its replica as one unit. Do not enable WAL.
"""
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

logger = logging.getLogger(__name__)


class DamagedCatalog(OSError):
    pass


def _digest(key, value):
    return hashlib.sha256((key + '\0' + value).encode()).digest()


class Catalog:
    def __init__(self, root, section):
        self.section = section
        folder = Path(root) / section
        name = 'profiles' if section == 'audio' else 'metadata'
        self.primary = folder / (name + '.sqlite3')
        self.mirror = folder / (name + '.mirror.sqlite3')

    def _check_paths(self):
        for path in (self.primary, self.mirror):
            if path.parent.is_symlink() or path.is_symlink():
                raise OSError('Unexpected metadata link')
            for tail in ('-journal', '-wal', '-shm'):
                if Path(str(path) + tail).is_symlink():
                    raise OSError('Unexpected metadata journal link')

    @staticmethod
    def _connect(path):
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=3)
        try:
            db.execute('PRAGMA cache_size=-256')
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _read(self, path, key, verify):
        if not path.exists():
            return None
        try:
            with closing(self._connect(path)) as db:
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if not version and not db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
                    return None  # Interrupted initial transaction.
                if version != 1:
                    raise OSError('Unsupported metadata version')
                if verify and db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise DamagedCatalog(path.name)
                if verify and not {'identity', 'documents'} <= {
                    row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }:
                    raise DamagedCatalog(path.name)
                if db.execute('SELECT section FROM identity').fetchall() != [(self.section,)]:
                    raise DamagedCatalog(path.name)
                sql = 'SELECT name, data, digest FROM documents'
                rows = db.execute(sql) if key is None else db.execute(sql + ' WHERE name=?', (key,))
                result = {}
                for name, value, digest in rows:
                    if not isinstance(name, str) or not isinstance(value, str) or _digest(name, value) != digest:
                        raise DamagedCatalog(path.name)
                    result[name] = json.loads(value)
                return result
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise DamagedCatalog(path.name) from exc
        except sqlite3.Error as exc:
            if (getattr(exc, 'sqlite_errorcode', 0) & 255) in (11, 26):
                raise DamagedCatalog(path.name) from exc
            raise OSError('Unable to read metadata') from exc

    @staticmethod
    def _isolate(target):
        suffix = '.' + uuid4().hex + '.damaged'
        for ext in ('-journal', '-wal', '-shm', ''):
            part = Path(str(target) + ext)
            if part.exists():
                part.rename(Path(str(target) + suffix + ext))

    def _restore(self, source, target):
        # Only copy a verified peer. Keep damaged bytes for diagnosis.
        temp = target.with_suffix('.restoring')
        for ext in ('-journal', '-wal', '-shm', ''):
            part = Path(str(temp) + ext)
            if part.is_symlink():
                raise OSError('Unexpected metadata restore link')
            part.unlink(missing_ok=True)
        os.close(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with closing(self._connect(source)) as src, closing(self._connect(temp)) as dst:
                src.backup(dst)
            if self._read(temp, None, True) != self._read(source, None, True):
                raise DamagedCatalog(target.name)
            self._isolate(target)
            os.replace(temp, target)
            logger.warning('Restored %s from its verified peer', target.name)
        except sqlite3.Error as exc:
            raise OSError('Cannot restore metadata') from exc
        finally:
            temp.unlink(missing_ok=True)

    def verify(self, *, startup=False):
        self._check_paths()
        copies = []
        damaged = False
        for path in (self.primary, self.mirror):
            try:
                copies.append(self._read(path, None, True))
            except DamagedCatalog:
                damaged = True
                copies.append(None)
        first, second = copies
        if first is None and second is None:
            if damaged:
                if not startup:
                    raise DamagedCatalog('No valid copy of ' + self.section)
                # Only before starting workers. Never do this for a lock, I/O
                # error, newer schema or conflicting but readable copies.
                self._isolate(self.primary)
                self._isolate(self.mirror)
                logger.error('No valid %s catalog. Isolated damaged files. Restore from backup.', self.section)
            return None
        if first is None:
            self._restore(self.mirror, self.primary)
            return second
        if second is None:
            self._restore(self.primary, self.mirror)
        elif first != second:
            raise DamagedCatalog('Conflicting copies of ' + self.section)
        return first

    def read(self, key=None):
        self._check_paths()
        try:
            result = self._read(self.primary, key, False)
            if result is not None or not self.mirror.exists():
                return result
        except DamagedCatalog:
            pass
        result = self.verify()
        if key is None or result is None:
            return result
        return {key: result[key]} if key in result else {}

    def write(self, documents, *, replace=False):
        self._check_paths()
        self.primary.parent.mkdir(mode=0o700, exist_ok=True)
        if self.primary.exists() or self.mirror.exists():
            self.verify()
        encoded = []
        for name, value in documents.items():
            if value is not None:
                payload = json.dumps(value, separators=(',', ':'))
                encoded.append((name, payload, _digest(name, payload)))
        for path in (self.primary, self.mirror):
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        try:
            with closing(self._connect(self.primary)) as db, db:
                db.execute('ATTACH DATABASE ? AS replica', (str(self.mirror),))
                db.execute('PRAGMA replica.cache_size=-256')
                for schema in ('main', 'replica'):
                    if db.execute(f'PRAGMA {schema}.journal_mode').fetchone()[0] != 'delete':
                        raise OSError('Unsafe catalog journal mode')
                    db.execute(f'PRAGMA {schema}.synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                for schema in ('main', 'replica'):
                    if db.execute(f'PRAGMA {schema}.user_version').fetchone()[0] == 0:
                        db.execute(f'CREATE TABLE {schema}.identity(section TEXT PRIMARY KEY)')
                        db.execute(f'INSERT INTO {schema}.identity VALUES (?)', (self.section,))
                        db.execute(f'CREATE TABLE {schema}.documents (name TEXT PRIMARY KEY, '
                                   'data TEXT NOT NULL, digest BLOB NOT NULL) WITHOUT ROWID')
                        db.execute(f'PRAGMA {schema}.user_version=1')
                    if (db.execute(f'PRAGMA {schema}.user_version').fetchone()[0] != 1
                            or db.execute(f'SELECT section FROM {schema}.identity').fetchall() != [(self.section,)]):
                        raise OSError('Invalid catalog identity')
                    if replace:
                        db.execute(f'DELETE FROM {schema}.documents')
                    else:
                        db.executemany(f'DELETE FROM {schema}.documents WHERE name=?',
                                       ((k,) for k, v in documents.items() if v is None))
                    db.executemany(f'INSERT OR REPLACE INTO {schema}.documents VALUES (?,?,?)', encoded)
        except sqlite3.Error as exc:
            raise OSError('Catalog publication failed') from exc
