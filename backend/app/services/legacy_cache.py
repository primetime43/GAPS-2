"""One-time import of rebuildable caches, never of settings or scan results."""
import json
import logging
from pathlib import Path
import sqlite3

logger = logging.getLogger(__name__)


def load(filename, sections):
    path = Path(filename)
    try:
        if path.is_symlink() or not path.is_file():
            return None, None
        stamp = path.stat()
        if stamp.st_size > 8 * 1024 * 1024:
            return None, None
        with path.open(encoding='utf-8') as stream:
            data = json.load(stream)
        if isinstance(data, dict) and any(k in data for k in sections) and all(
                isinstance(data.get(k, {}), dict) for k in sections):
            return data, stamp
    except (OSError, ValueError, RecursionError):
        logger.warning('Keeping unreadable cache %s', path.name)
    return None, None


def retire(filename, stamp, db):
    if not db or not stamp or db.in_transaction:
        return
    path = Path(filename)
    try:
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            return
        current = path.stat()
        if not path.is_symlink() and (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) == (
                stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns):
            path.unlink()
    except (OSError, sqlite3.Error):
        logger.warning('Legacy cache cleanup deferred for %s', path.name)
