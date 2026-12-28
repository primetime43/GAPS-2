"""Immutable audio snapshots. The profile publishes the run id."""
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from app.services import config_store

logger = logging.getLogger(__name__)
BATCH_SIZE = 500
TIMEOUT = 3

_LABELS = """
CREATE TABLE IF NOT EXISTS audio_labels (
    run TEXT NOT NULL REFERENCES audio_runs, key TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (run, key)
);
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audio_runs (
    run TEXT PRIMARY KEY, scope TEXT NOT NULL, profile TEXT NOT NULL, metadata TEXT
);
CREATE INDEX IF NOT EXISTS audio_owner ON audio_runs(scope, profile);
CREATE TABLE IF NOT EXISTS audio_movies (
    run TEXT NOT NULL REFERENCES audio_runs, position INTEGER NOT NULL,
    media_id TEXT NOT NULL, title TEXT NOT NULL, payload TEXT NOT NULL,
    library_index INTEGER NOT NULL,
    PRIMARY KEY (run, position), UNIQUE (run, media_id, library_index)
);
CREATE TABLE IF NOT EXISTS audio_groups (
    run TEXT NOT NULL REFERENCES audio_runs, position INTEGER NOT NULL,
    group_id TEXT NOT NULL, name TEXT NOT NULL, payload TEXT NOT NULL,
    complete INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run, position), UNIQUE (run, group_id)
);
CREATE TABLE IF NOT EXISTS audio_members (
    run TEXT NOT NULL, movie_position INTEGER NOT NULL, group_position INTEGER NOT NULL,
    PRIMARY KEY (run, movie_position, group_position),
    FOREIGN KEY (run, movie_position) REFERENCES audio_movies(run, position),
    FOREIGN KEY (run, group_position) REFERENCES audio_groups(run, position)
);
CREATE INDEX IF NOT EXISTS audio_group_members ON audio_members(run, group_position);
""" + _LABELS

# Version 1 had exactly one library per run. Keep its original positions, run
# ids and payloads so existing profile pointers stay valid across the upgrade.
_UPGRADE = """
DROP INDEX audio_group_members;
ALTER TABLE audio_members RENAME TO old_members;
ALTER TABLE audio_movies RENAME TO old_movies;
""" + _SCHEMA + """
INSERT INTO audio_movies SELECT run, position, media_id, title, payload, 0 FROM old_movies;
INSERT INTO audio_members
    SELECT a.run, m.position, a.group_position
    FROM old_members a JOIN old_movies m ON m.run=a.run AND m.media_id=a.media_id;
DROP TABLE old_members;
DROP TABLE old_movies;
"""


def _initialize(db, create):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == 3:
        return
    if version not in (1, 2) and not (version == 0 and create):
        raise sqlite3.DatabaseError('Unsupported scan database version')
    with db:
        db.execute('BEGIN IMMEDIATE')
        # Another connection may have completed the upgrade while we waited.
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 3:
            return
        if version == 1 and db.execute('PRAGMA foreign_key_check').fetchone():
            raise sqlite3.IntegrityError('Invalid audio snapshot relationships')
        if version not in (0, 1, 2):
            raise sqlite3.DatabaseError('Unsupported scan database version')
        # executescript would implicitly commit the transaction before the DDL.
        script = {0: _SCHEMA, 1: _UPGRADE, 2: _LABELS}[version]
        for statement in script.split(';'):
            if statement.strip():
                db.execute(statement)
        db.execute('PRAGMA user_version=3')


def _path():
    return os.path.join(config_store.data_dir(), 'scans.sqlite3')


@contextmanager
def _connect(*, create=False):
    path = _path()
    if create:
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    elif not os.path.isfile(path):
        raise sqlite3.DatabaseError('Missing scan database')
    db = sqlite3.connect(path, timeout=TIMEOUT)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=FULL')
        _initialize(db, create)
        yield db
    finally:
        db.close()


class LibraryIndex:
    """Disposable metadata for one library. Keep only the current page in Python."""

    def __init__(self, db):
        self.db = db
        db.execute('CREATE TABLE lookup (id TEXT PRIMARY KEY, payload TEXT NOT NULL) WITHOUT ROWID')

    def clear(self):
        with self.db:
            self.db.execute('DELETE FROM lookup')

    def add(self, pairs):
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO lookup VALUES (?,?)',
                                ((key, json.dumps(value)) for key, value in pairs))

    def page(self, keys):
        values = list(dict.fromkeys(str(key) for key in keys if key is not None))
        result = {}
        for start in range(0, len(values), BATCH_SIZE):
            batch = values[start:start + BATCH_SIZE]
            marks = ','.join('?' for _ in batch)
            for key, value in self.db.execute(f'SELECT id, payload FROM lookup WHERE id IN ({marks})', batch):
                result[key] = json.loads(value)
        return result


@contextmanager
def library_index():
    # SQLite's empty filename creates a private, automatically removed temp file.
    db = sqlite3.connect('')
    try:
        db.execute('PRAGMA cache_size=-1024')
        yield LibraryIndex(db)
    finally:
        db.close()


def group_labels(row):
    for group in row.get('collections', ()):
        yield f"collection/{group['id']}", group['name']
    if row.get('seriesId'):
        key = f"show/{row['seriesId']}"
        name = row['seriesTitle'] or ''
        season = row['season']
        yield key, name
        yield f"{key}/season/{season if season is not None else 'unknown'}", name


class Snapshot:
    def __init__(self, db, run):
        self.db = db
        self.run = run
        self.count = 0

    def append(self, rows, library_index=0):
        with self.db:
            self.db.executemany('INSERT INTO audio_movies VALUES (?,?,?,?,?,?)', (
                (self.run, self.count + i, row['id'], row['title'], payload, library_index)
                for i, (row, payload) in enumerate(rows)
            ))
            # Plex collections are inline. Series and season labels follow the
            # same last-occurrence rule as the legacy JSON exclusion map.
            labels = dict(pair for row, _ in rows for pair in group_labels(row))
            if labels:
                self.db.executemany('INSERT OR REPLACE INTO audio_labels VALUES (?,?,?)',
                                    ((self.run, key, label) for key, label in labels.items()))
        self.count += len(rows)

    def add_groups(self, position, groups):
        with self.db:
            self.db.executemany('INSERT INTO audio_groups VALUES (?,?,?,?,?,0)', (
                (self.run, position + i, group['id'], group['name'], json.dumps(group))
                for i, group in enumerate(groups)
            ))

    def groups(self):
        position = -1
        while True:
            page = self.db.execute("""
                SELECT position, group_id FROM audio_groups
                WHERE run=? AND position>? ORDER BY position LIMIT ?
            """, (self.run, position, BATCH_SIZE)).fetchall()
            if not page:
                return
            yield from page
            position = page[-1][0]

    def add_members(self, position, movies):
        with self.db:
            self.db.executemany("""
                INSERT INTO audio_members
                SELECT run, position, ? FROM audio_movies WHERE run=? AND media_id=?
            """, ((position, self.run, movie['Id']) for movie in movies))

    def complete_group(self, position):
        with self.db:
            self.db.execute('UPDATE audio_groups SET complete=1 WHERE run=? AND position=?',
                            (self.run, position))

    def collection_bytes(self):
        # Match len(json.dumps(groups)) including [] and comma-space separators.
        return self.db.execute("""
            SELECT coalesce(sum(length(g.payload) + 2), 0) + 2 * (? - count(DISTINCT a.movie_position))
            FROM audio_members a JOIN audio_groups g
              ON g.run=a.run AND g.position=a.group_position
            WHERE a.run=? AND g.complete=1
        """, (self.count, self.run)).fetchone()[0]

    def finish(self, metadata):
        with self.db:
            self.db.execute('UPDATE audio_runs SET metadata=? WHERE run=?',
                            (json.dumps(metadata), self.run))


@contextmanager
def build(scope, profile):
    run = uuid4().hex
    with _connect(create=True) as db:
        with db:
            db.execute('INSERT INTO audio_runs VALUES (?,?,?,NULL)', (run, scope, profile))
        yield Snapshot(db, run)


def purge(scope, profile, keep=None):
    """Called only by the profile's sole worker or after profile deletion."""
    try:
        if not os.path.isfile(_path()):
            return
        with _connect() as db:
            while True:
                old = db.execute('SELECT run FROM audio_runs WHERE scope=? AND profile=? AND run IS NOT ? LIMIT 1',
                                 (scope, profile, keep)).fetchone()
                if not old:
                    return
                for table in ('audio_labels', 'audio_members', 'audio_groups', 'audio_movies'):
                    while True:
                        with db:
                            deleted = db.execute(f'DELETE FROM {table} WHERE rowid IN '
                                                 f'(SELECT rowid FROM {table} WHERE run=? LIMIT ?)',
                                                 (*old, BATCH_SIZE)).rowcount
                        if deleted < BATCH_SIZE:
                            break
                with db:
                    db.execute('DELETE FROM audio_runs WHERE run=?', old)
    except (sqlite3.Error, OSError):
        logger.warning('Could not reclaim unused audio snapshots.')


def _metadata(db, profile):
    row = db.execute('SELECT metadata FROM audio_runs WHERE run=? AND scope=? AND profile=?',
                     (profile['snapshot'], profile['scope'], profile['id'])).fetchone()
    if not row or not row[0]:
        raise sqlite3.DatabaseError('Missing audio snapshot')
    return json.loads(row[0])


@contextmanager
def read(profile):
    with _connect() as db:
        db.execute('BEGIN')
        yield _metadata(db, profile), _rows(db, profile['snapshot'])


def _rows(db, run):
    last = row = None
    for position, payload, group in db.execute("""
        SELECT m.position, m.payload, g.payload FROM audio_movies m
        LEFT JOIN audio_members a ON a.run=m.run AND a.movie_position=m.position
        LEFT JOIN audio_groups g ON g.run=a.run AND g.position=a.group_position AND g.complete=1
        WHERE m.run=? ORDER BY m.position, a.group_position
    """, (run,)):
        if position != last:
            if row is not None:
                yield row
            row = json.loads(payload)
            last = position
        if group:
            row['collections'].append(json.loads(group))
    if row is not None:
        yield row


def label(profile, key):
    kind, _, identity = key.partition('/')
    with _connect() as db:
        _metadata(db, profile)
        params = (profile['snapshot'], identity)
        if kind == 'item':
            # Match exclusion_labels: the last occurrence supplies the shared label.
            row = db.execute('SELECT title FROM audio_movies WHERE run=? AND media_id=? '
                             'ORDER BY library_index DESC LIMIT 1', params).fetchone()
        else:
            row = db.execute('SELECT label FROM audio_labels WHERE run=? AND key=?',
                             (profile['snapshot'], key)).fetchone()
        if row is None and kind == 'collection':
            row = db.execute("""
                SELECT name FROM audio_groups g WHERE run=? AND group_id=? AND complete=1
                AND EXISTS (SELECT 1 FROM audio_members WHERE run=g.run AND group_position=g.position)
            """, params).fetchone()
        return row[0] if row else None
