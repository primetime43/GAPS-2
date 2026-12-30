"""Bounded recovery for idempotent result reads, before sending any bytes."""
import errno
import logging
import sqlite3
import time
from contextlib import contextmanager
from functools import wraps

logger = logging.getLogger(__name__)
MESSAGES = {
    'busy': 'The SQLite database is temporarily busy. Try again shortly.',
    'full': 'Storage is full. Check both the data and temporary volumes.',
    'sqlite': 'Could not access the SQLite database.',
    'corrupt': 'The saved SQLite database is damaged or invalid.',
    'disk': 'Could not access local storage. Check the volume and permissions.',
    'filters': 'Invalid filters or page parameters.',
    'saved': 'Could not read the saved result.',
    'plex': 'Could not read the selected Plex libraries.',
    'jellyfin': 'Could not read the selected Jellyfin libraries.',
    'emby': 'Could not read the selected Emby libraries.',
}


def category(error, fallback='saved'):
    code = sqlite_code(error)
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return 'busy'
    if code == sqlite3.SQLITE_FULL or getattr(error, 'errno', None) in (errno.ENOSPC, getattr(errno, 'EDQUOT', -1)):
        return 'full'
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return 'corrupt'
    if code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN):
        return 'disk'
    if code is not None:
        return 'sqlite'
    if fallback in ('plex', 'jellyfin', 'emby'):
        return fallback
    return 'disk' if isinstance(error, OSError) else fallback


def report(operation, error, fallback='saved'):
    """Only internal operation names, fixed categories and numeric codes, never exception text."""
    kind = category(error, fallback)
    status = getattr(getattr(error, 'response', None), 'status_code', None)
    codes = (getattr(error, 'sqlite_errorcode', None), getattr(error, 'errno', None), status)
    logger.warning('operation=%s category=%s sqlite=%s errno=%s http=%s',
                   operation, kind, *(value if type(value) is int else None for value in codes))
    return kind


def sqlite_code(error):
    # Keep explicit causes from domain errors, never parse private error text.
    for _ in range(8):
        if error is None:
            break
        if isinstance(error, sqlite3.Error):
            return getattr(error, 'sqlite_errorcode', 0) & 255
        error = error.__cause__
    return None


@contextmanager
def use_projection(index):
    """A failed write to a disposable index can leave it unusable (e.g. SQLITE_FULL)."""
    with index.lock:
        try:
            yield
        except (sqlite3.Error, OSError) as exc:
            if index.db is not None and category(exc) != 'busy':
                index.db.close()
                index.db = None
            raise


def retry_read(read):
    @wraps(read)
    def wrapped(*args, **kwargs):
        for attempt, delay in enumerate((0.1, 0.3, None), 1):
            try:
                return read(*args, **kwargs)
            except Exception as error:
                if sqlite_code(error) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                logger.warning('operation=%s category=busy attempt=%d/3 sqlite=%d',
                               read.__name__, attempt, sqlite_code(error))
                if delay is None:
                    raise
            # Locks and cursors have unwound. Revalidate the snapshot on reentry.
            time.sleep(delay)
    return wrapped
