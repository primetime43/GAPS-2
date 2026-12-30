"""Bounded recovery for idempotent result reads, before sending any bytes."""
import sqlite3
import time
from functools import wraps


def sqlite_code(error):
    # Keep explicit causes from domain errors, never parse private error text.
    while error is not None:
        if isinstance(error, sqlite3.Error):
            return getattr(error, 'sqlite_errorcode', 0) & 255
        error = error.__cause__
    return None


def retry_read(read):
    @wraps(read)
    def wrapped(*args, **kwargs):
        for delay in (0.1, 0.3, None):
            try:
                return read(*args, **kwargs)
            except Exception as error:
                if delay is None or sqlite_code(error) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
            # Locks and cursors have unwound. Revalidate the snapshot on reentry.
            time.sleep(delay)
    return wrapped
