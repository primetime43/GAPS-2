"""Immutable audio snapshots. The profile publishes the run id."""
import json
import logging
import os
import re
import unicodedata
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from uuid import uuid4

from app.services import config_store, exclusion_store, movie_store, storage_errors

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


def _legacy_path():
    return os.path.join(config_store._DATA_DIR, 'scans.sqlite3')


def _audio_root(profile_id):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', profile_id):
        raise ValueError('Invalid audio profile id')
    root = Path(config_store.data_dir()) / 'audio'
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def _generation(profile_id, run):
    if not isinstance(run, str) or not re.fullmatch('[a-f0-9]{32}', run):
        return None
    root = _audio_root(profile_id)
    matches = list(root.glob(f'audio_*_{profile_id}.{run}.sqlite3'))
    if len(matches) > 1 or (matches and matches[0].is_symlink()):
        raise OSError('Ambiguous audio generation')
    return str(matches[0]) if matches else None


def _path(profile_id):
    """Resolve the published file, including profiles saved before rotation."""
    root = _audio_root(profile_id)
    profile = config_store.get('audio_scan_profiles', {}).get(profile_id, {})
    current = _generation(profile_id, profile.get('snapshot'))
    if current:
        return current
    matches = list(root.glob(f'audio_*_{profile_id}.sqlite3'))
    if len(matches) > 1:
        raise OSError('Ambiguous audio database')
    if matches:
        return str(matches[0])
    kind = 'tv' if profile.get('kind') == 'tv' else 'movies'
    name = unicodedata.normalize('NFKD', profile.get('name', '')).encode('ascii', 'ignore').decode()
    slug = re.sub('[^a-z0-9]+', '-', name.lower()).strip('-')[:40] or 'profile'
    return str(root / f'audio_{kind}_{slug}_{profile_id}.sqlite3')


def _saved_path(profile):
    current = _generation(profile['id'], profile['snapshot'])
    if current:
        return current
    path = _path(profile['id'])
    if os.path.isfile(_legacy_path()):
        if os.path.isfile(path):
            with _connect(path=path) as db:
                if db.execute('SELECT 1 FROM audio_runs WHERE run=?', (profile['snapshot'],)).fetchone():
                    return path
        return _legacy_path()
    return path


# A page, export or projection may still be using the old snapshot. Only
# guard registration and unlink, never hold this lock while reading SQLite.
_file_lock = threading.Lock()
_readers = {}
_retired = {}


def _unlink(path, identity):
    try:
        if not os.path.islink(path) and os.path.samestat(identity, os.stat(path)):
            os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as error:
        storage_errors.report('audio.cleanup', error)


def _retire(path, identity):
    with _file_lock:
        if path in _readers:
            _retired[path] = identity
        else:
            _unlink(path, identity)


@contextmanager
def _pinned(profile):
    path = _saved_path(profile)
    with _file_lock:
        if path in _retired or not os.path.isfile(path):
            raise sqlite3.DatabaseError('Missing audio snapshot')
        _readers[path] = _readers.get(path, 0) + 1
    try:
        yield path
    finally:
        with _file_lock:
            _readers[path] -= 1
            if not _readers[path]:
                del _readers[path]
                if path in _retired:
                    _unlink(path, _retired.pop(path))


@contextmanager
def _connect(profile_id=None, *, create=False, path=None):
    if path is None:
        path = _path(profile_id)
    if create:
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    elif not os.path.isfile(path):
        raise sqlite3.DatabaseError('Missing scan database')
    # ATTACH inherits URI handling from the main connection. The legacy
    # database must open with mode=ro even on builds without SQLITE_USE_URI.
    db = sqlite3.connect(path, timeout=TIMEOUT, uri=True)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA cache_size=-512')
        db.execute('PRAGMA synchronous=FULL')
        _initialize(db, create)
        yield db
    finally:
        db.close()


def _corrupt(error):
    return getattr(error, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _isolate(path):
    dest = path + '.' + uuid4().hex + '.damaged'
    for suffix in ('-journal', '-wal', '-shm', ''):
        if os.path.isfile(path + suffix):
            os.replace(path + suffix, dest + suffix)
    logger.warning('Isolated damaged Audio database %s', os.path.basename(dest))


def recover():
    """Only before the worker starts. Committed runs are never selected by this cleanup."""
    root = Path(config_store.data_dir()) / 'audio'
    for path in [Path(_legacy_path()), *root.glob('audio_*.sqlite3')]:
        if path.is_file():
            _recover_file(str(path))


def migrate_shared():
    """Copy only published generations, retrying any unfinished profile next boot."""
    legacy = Path(_legacy_path())
    if not legacy.is_file():
        return
    try:
        profiles = config_store.get('audio_scan_profiles')
        if not profiles or not isinstance(profiles, dict):
            return
        with _connect(path=str(legacy)) as source:
            if source.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise sqlite3.DatabaseError('Unhealthy legacy Audio database')
        for pid, profile in profiles.items():
            run = profile.get('snapshot')
            if not run:
                continue
            if pid != profile.get('id'):
                raise ValueError('Mismatched profile')
            with _connect(pid, create=True) as db:
                db.execute('ATTACH DATABASE ? AS legacy', (legacy.resolve().as_uri() + '?mode=ro',))
                if not db.execute('SELECT 1 FROM audio_runs WHERE run=?', (run,)).fetchone():
                    with db:
                        db.execute('BEGIN')
                        db.execute('INSERT INTO audio_runs SELECT * FROM legacy.audio_runs '
                                   'WHERE run=? AND scope=? AND profile=? AND metadata IS NOT NULL',
                                   (run, profile['scope'], pid))
                        _metadata(db, profile)
                        for table in ('audio_movies', 'audio_labels', 'audio_groups', 'audio_members'):
                            db.execute(f'INSERT INTO {table} SELECT * FROM legacy.{table} WHERE run=?', (run,))
                        if db.execute('PRAGMA main.foreign_key_check').fetchone():
                            raise sqlite3.IntegrityError('Invalid Audio membership')
                _metadata(db, profile)
                if db.execute('PRAGMA main.quick_check').fetchone() != ('ok',):
                    raise sqlite3.DatabaseError('Unhealthy migrated database')
        # All published pointers have been resolved in their own file.
        if any(p.get('snapshot') for p in profiles.values()):
            legacy.unlink()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        logger.warning('Audio migration deferred. Keeping the original database.', exc_info=True)


def _recover_file(path):
    try:
        with _connect(path=path) as db:
            # Rotated files hold just one run. Startup reconciles them against
            # the durable profile pointer after legacy migrations have run.
            if re.search(r'\.[a-f0-9]{32}\.sqlite3$', path):
                return
            for old in db.execute('SELECT run FROM audio_runs WHERE metadata IS NULL').fetchall():
                _discard(db, old)
    except (OSError, sqlite3.Error) as error:
        if _corrupt(error):
            _isolate(path)
        else:
            logger.warning('Audio cleanup deferred: %s', error)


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
            encode = json.JSONEncoder(separators=(',', ':')).encode
            movie_store.insert_payloads(self.db, 'INSERT OR REPLACE INTO lookup',
                                        ((key, encode(value)) for key, value in pairs))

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


def _field_key(db, run, schema='main'):
    # Older snapshots store the full run string. New ones use a stable integer
    # primary key, independent of VACUUM and of other generations being read.
    if db.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE name='audio_field_runs'").fetchone():
        row = db.execute(f'SELECT id FROM {schema}.audio_field_runs WHERE run=?', (run,)).fetchone()
        if row:
            return row[0]
    return run


# Part of the on-disk format. Keep these bytes fixed across releases. Short
# records benefit from a shared dictionary without depending on other rows.
_ROW_DICTIONARY = (
    b'{"id":"","title":"","library":"","languages":[],"missing":[],"year":null,'
    b'"status":"issues","missingPreferred":true,"posterUrl":null,"seriesId":null,'
    b'"seriesTitle":null,"season":null,"episode":null,"webUrl":null,'
    b'"seriesWebUrl":null,"seasonWebUrl":null,"collections":[],"versions":[],'
    b'"unknown":null,"belowMinimum":false,"multilingual":false,"height":null}'
)


def _pack_row(row, payload):
    # Keep inline collection rows available to json_each. The other fields
    # used by filters are already in audio_fields. Only page reads need the
    # full row. Store independently decodable records, never a whole batch.
    if len(payload) < 128 or row.get('collections'):
        return payload
    raw = payload.encode('utf-8')
    encoder = zlib.compressobj(1, wbits=12, memLevel=3, zdict=_ROW_DICTIONARY)
    packed = encoder.compress(raw) + encoder.flush()
    return packed if len(packed) + 24 < len(raw) else payload


def _row_json(payload):
    if isinstance(payload, str):
        return payload
    try:
        decoder = zlib.decompressobj(zdict=_ROW_DICTIONARY)
        raw = decoder.decompress(payload)
        if not decoder.eof or decoder.unused_data:
            raise sqlite3.DatabaseError('Incomplete compressed Audio row')
        return raw.decode('utf-8')
    except (zlib.error, UnicodeError) as exc:
        raise sqlite3.DatabaseError('Damaged compressed Audio row') from exc


class Snapshot:
    def __init__(self, db, run):
        self.db = db
        self.run = run
        self.count = 0
        self.populated_libraries = set()
        self.inline_collections = False
        self.simple_titles = True
        self.simple_libraries = self.simple_series = True
        self.available = set()
        self._write_time = self._field_time = 0.0
        # Keep filter fields beside the snapshot. The run is invisible until finish.
        db.execute("""CREATE TABLE IF NOT EXISTS audio_fields (
            run, position, library, year, status, langs, unknown, missing, n, signature,
            series, series_title, season, number, poster, series_url, season_url,
            PRIMARY KEY(run, position)) WITHOUT ROWID""")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS audio_field_runs (
                id INTEGER PRIMARY KEY, run TEXT NOT NULL UNIQUE REFERENCES audio_runs)""")
            db.execute('INSERT OR IGNORE INTO audio_field_runs(run) VALUES (?)', (run,))
            self.field_key = _field_key(db, run)

    def _fields(self, pos, row, links):
        codes = ','.join(row.get('languages', ()))
        versions = row.get('versions')
        signature = codes
        count = len(row.get('languages', ()))
        if versions:
            signature = '|'.join(sorted({','.join(v['languages']) for v in versions}))
            count = max(len(v['languages']) for v in versions)
        poster = None
        show_url, season_url = row.get('seriesWebUrl'), row.get('seasonWebUrl')
        if row.get('seriesId'):
            # The untyped fields accept either a literal URL (also all older
            # snapshots) or the first position for that exact column and URL.
            # References never chain, cross a batch or leave this generation.
            def link(column):
                url = row.get(column)
                if not url:
                    return url
                first = links.setdefault((column, url), pos)
                return url if first == pos else first

            poster, show_url, season_url = link('posterUrl'), link('seriesWebUrl'), link('seasonWebUrl')
        return (self.field_key, pos, row.get('library'), row.get('year'), row.get('status'),
                ',' + codes + ',', row.get('unknown') is not None, row.get('missingPreferred'),
                count, signature, 'show/' + str(row['seriesId']) if row.get('seriesId') else None,
                row.get('seriesTitle') or '', row.get('season'), row.get('episode'),
                poster, show_url, season_url)

    def append(self, rows, library_index=0):
        started = time.perf_counter()
        # Record facts about this immutable generation while rows are in memory.
        # Older generations have neither hint and use the original SQL checks.
        self.inline_collections |= any(row.get('collections') for row, _ in rows)
        if self.simple_titles:
            self.simple_titles = all(re.fullmatch(r'[ a-zA-Z0-9]*', row['title'] or '') for row, _ in rows)
        if self.simple_libraries:
            self.simple_libraries = all(re.fullmatch(r'[ a-zA-Z0-9]*', name or '')
                                        for name in {row.get('library') for row, _ in rows})
        if self.simple_series:
            self.simple_series = all(re.fullmatch(r'[ a-zA-Z0-9]*', name or '')
                                     for name in {row.get('seriesTitle') for row, _ in rows})
        for row, _ in rows:
            self.available.update(filter(None, row.get('languages', ())))
        # Do the compression before acquiring the writer lock.
        records = [(self.run, self.count + i, row['id'], row['title'], _pack_row(row, payload), library_index)
                   for i, (row, payload) in enumerate(rows)]
        with self.db:
            movie_store.insert_batches(self.db, 'INSERT INTO audio_movies', records, 100)
            fields = time.perf_counter()
            # One sqlite3_step per chunk instead of yielding to competing scan
            # threads on every row. 50 * 17 stays below 999 bind parameters.
            links = {}
            movie_store.insert_batches(self.db, 'INSERT INTO audio_fields',
                                       (self._fields(self.count + i, row, links)
                                        for i, (row, _) in enumerate(rows)), 50)
            self._field_time += time.perf_counter() - fields
            # Plex collections are inline. Series and season labels follow the
            # same last-occurrence rule as the legacy JSON exclusion map.
            labels = dict(pair for row, _ in rows for pair in group_labels(row))
            if labels:
                movie_store.insert_batches(self.db, 'INSERT OR REPLACE INTO audio_labels',
                                           ((self.run, key, label) for key, label in labels.items()), 100)
        self.count += len(rows)
        if rows:
            self.populated_libraries.add(library_index)
        self._write_time += time.perf_counter() - started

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
        self.write_collections(((movie['Id'], position) for movie in movies), ())

    def complete_group(self, position):
        self.write_collections((), (position,))

    def write_collections(self, links, completed):
        """Publish only fully read collections, together with their last links."""
        with self.db:
            for batch in movie_store.batches(links, 499):
                values = ','.join(['(?,?)'] * len(batch))
                # Drive the indexed lookup from this page, including every
                # matching library and preserving duplicate detection.
                self.db.execute(f"""
                    INSERT INTO audio_members
                    WITH items(id,group_pos) AS (VALUES {values})
                    SELECT m.run, m.position, items.group_pos FROM items CROSS JOIN audio_movies m
                    WHERE m.run=? AND m.media_id=items.id
                """, (*(value for link in batch for value in link), self.run))
            if completed:
                marks = ','.join('?' for _ in completed)
                self.db.execute(f'UPDATE audio_groups SET complete=1 WHERE run=? AND position IN ({marks})',
                                (self.run, *completed))

    def collection_bytes(self):
        # Match len(json.dumps(groups)) including [] and comma-space separators.
        return self.db.execute("""
            SELECT coalesce(sum(length(g.payload) + 2), 0) + 2 * (? - count(DISTINCT a.movie_position))
            FROM audio_members a JOIN audio_groups g
              ON g.run=a.run AND g.position=a.group_position
            WHERE a.run=? AND g.complete=1
        """, (self.count, self.run)).fetchone()[0]

    def finish(self, metadata):
        metadata = dict(metadata, _projection=dict(
            inline=self.inline_collections, simple=self.simple_titles, library=self.simple_libraries,
            series_title=self.simple_series, available=sorted(self.available)))
        with self.db:
            self.db.execute('UPDATE audio_runs SET metadata=? WHERE run=?',
                            (json.dumps(metadata), self.run))
        logger.debug('Audio rows=%d append=%.3fs (including filter fields=%.3fs)',
                     self.count, self._write_time, self._field_time)


@contextmanager
def build(scope, profile, *, previous=None):
    run = uuid4().hex
    path = _path(profile)
    if previous and os.path.isfile(path):
        # Don't replace an unsupported schema or bypass an existing writer.
        with _connect(path=path) as old:
            old.execute('BEGIN IMMEDIATE')
            old.rollback()
        stem = re.sub(r'(?:\.[0-9a-f]{32})?\.sqlite3$', '', path)
        path = f'{stem}.{run}.sqlite3'
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with _connect(path=path, create=True) as db:
        with db:
            db.execute('INSERT INTO audio_runs VALUES (?,?,?,NULL)', (run, scope, profile))
        snapshot = Snapshot(db, run)
        yield snapshot
        if previous:
            # Validate the sealed database before changing the profile pointer.
            _metadata(db, dict(id=profile, scope=scope, snapshot=run))
            count, last = db.execute('SELECT count(*), max(position) FROM audio_movies WHERE run=?', (run,)).fetchone()
            if count != snapshot.count or (count and last != count - 1):
                raise sqlite3.IntegrityError('Incomplete Audio generation')


def _discard(db, old):
    started = time.perf_counter()
    # Delete in primary-key order to avoid journaling the same
    # pages repeatedly. Keep each write transaction bounded.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='audio_fields'").fetchone():
        key = _field_key(db, old[0])
        while True:
            with db:
                n = db.execute("""DELETE FROM audio_fields WHERE run=? AND position <= (
                    SELECT max(position) FROM (SELECT position FROM audio_fields WHERE run=?
                    ORDER BY position LIMIT ?))""", (key, key, 4 * BATCH_SIZE)).rowcount
            if n < 4 * BATCH_SIZE:
                break
    for table, order in (('audio_labels', 'key'), ('audio_members', 'movie_position,group_position'),
                         ('audio_groups', 'position'), ('audio_movies', 'position')):
        while True:
            with db:
                deleted = db.execute(f'DELETE FROM {table} WHERE rowid IN '
                                     f'(SELECT rowid FROM {table} WHERE run=? ORDER BY {order} LIMIT ?)',
                                     (*old, 4 * BATCH_SIZE)).rowcount
            if deleted < 4 * BATCH_SIZE:
                break
    with db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='audio_field_runs'").fetchone():
            db.execute('DELETE FROM audio_field_runs WHERE run=?', old)
        db.execute('DELETE FROM audio_runs WHERE run=?', old)
    logger.debug('Audio generation cleanup=%.3fs', time.perf_counter() - started)


def remove_profile(scope, profile):
    try:
        _retire_files(scope, profile, None)
    except (OSError, sqlite3.Error):
        logger.warning('Could not remove retired audio database.')


def import_legacy_result(profile, profiles):
    """Only during startup. Unknown profile ids and incomplete files remain untouched."""
    pid = profile['id']
    path = Path(config_store.data_dir()) / f'audio_scan_result_{pid}.json'
    if path.is_symlink() or not path.is_file():
        return
    try:
        result = movie_store.read_legacy_result(path, ('rows',))
        rows = result.pop('rows')
        settings = result['settings']
        libraries = settings['libraries']
        if (not isinstance(rows, movie_store.Rows) or settings['kind'] != profile['kind']
                or not isinstance(libraries, list) or not libraries):
            raise ValueError('Invalid legacy audio scan')
        codes = set()
        with build(profile['scope'], pid) as snapshot:
            batch = []
            index = None
            for row in rows:
                library = libraries.index(row['library'])
                if batch and (library != index or len(batch) == BATCH_SIZE):
                    snapshot.append(batch, index)
                    batch = []
                index = library
                codes.update(row['languages'])
                codes.update(row['missing'])
                batch.append((row, movie_store._encode(row)))
            if batch:
                snapshot.append(batch, index)
            snapshot.finish(dict(result, codes=sorted(codes)))
            if snapshot.db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('Invalid migrated audio database')
            for before, after in zip(rows, _rows(snapshot.db, snapshot.run), strict=True):
                if before != after:
                    raise ValueError('Audio row mismatch')
        updated = dict(profile, snapshot=snapshot.run)
        config_store.put('audio_scan_profiles', {**profiles, pid: updated})
        profile.update(updated)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        logger.warning('Keeping legacy Audio result %s for retry', pid, exc_info=True)


def _retire_legacy_result(db, scope, profile, keep):
    if not keep or not re.fullmatch('[a-f0-9]{32}', profile):
        return
    path = Path(config_store.data_dir()) / f'audio_scan_result_{profile}.json'
    if path.is_symlink() or not path.is_file():
        return
    # The old updater restores config.enc but does not restore Audio sidecars.
    # Keep the result with its original profile until the upgrade is confirmed.
    if (path.parent / exclusion_store.RECEIPT).exists():
        return
    profiles = config_store.get('audio_scan_profiles', {})
    saved = profiles.get(profile) if isinstance(profiles, dict) else None
    if not isinstance(saved, dict) or (saved.get('id'), saved.get('scope'), saved.get('snapshot')) != (
            profile, scope, keep):
        return
    if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
        return
    if not isinstance(_metadata(db, saved), dict):
        return
    for _ in _rows(db, keep):
        pass
    size = path.stat().st_size
    path.unlink()
    logger.info('Retired verified legacy Audio result %s (%d bytes)', profile, size)


def _retire_files(scope, profile, active):
    """Retire only databases owned exclusively by this profile and scope."""
    root = _audio_root(profile)
    pattern = re.compile(rf'audio_(?:movies|tv)_[a-z0-9-]+_{profile}(?:\.[a-f0-9]{{32}})?\.sqlite3')
    for candidate in root.glob(f'audio_*_{profile}*.sqlite3'):
        path = str(candidate)
        if path == active or candidate.is_symlink() or not pattern.fullmatch(candidate.name):
            continue
        try:
            identity = candidate.stat()
            # A stop between O_EXCL and the first SQLite commit leaves a
            # zero-byte generation. No valid SQLite records can be present.
            if identity.st_size or not re.search(r'\.[0-9a-f]{32}\.sqlite3$', path):
                with _connect(path=path) as db:
                    if db.execute('SELECT 1 FROM audio_runs WHERE scope<>? OR profile<>? LIMIT 1',
                                  (scope, profile)).fetchone():
                        continue
            _retire(path, identity)
        except (sqlite3.Error, OSError) as error:
            storage_errors.report('audio.cleanup', error)


def purge(scope, profile, keep=None):
    """Called only by the profile's sole worker or after profile deletion."""
    try:
        path = _path(profile)
        if not os.path.isfile(path):
            return
        with _connect(path=path) as db:
            if keep and not db.execute('SELECT 1 FROM audio_runs WHERE scope=? AND profile=? AND run=?',
                                       (scope, profile, keep)).fetchone():
                # An unresolved pointer must never erase the fallback file.
                return
            while True:
                old = db.execute('SELECT run FROM audio_runs WHERE scope=? AND profile=? AND run IS NOT ? LIMIT 1',
                                 (scope, profile, keep)).fetchone()
                if not old:
                    _retire_legacy_result(db, scope, profile, keep)
                    break
                _discard(db, old)
            if keep and db.execute('SELECT 1 FROM audio_runs WHERE scope=? AND profile=? AND run=? '
                                   'AND metadata IS NOT NULL', (scope, profile, keep)).fetchone():
                _retire_files(scope, profile, path)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as error:
        storage_errors.report('audio.cleanup', error)


def _metadata(db, profile):
    row = db.execute('SELECT metadata FROM audio_runs WHERE run=? AND scope=? AND profile=?',
                     (profile['snapshot'], profile['scope'], profile['id'])).fetchone()
    if not row or not row[0]:
        raise sqlite3.DatabaseError('Missing audio snapshot')
    return json.loads(row[0])


@contextmanager
def read(profile):
    with _pinned(profile) as path, _connect(path=path) as db:
        db.execute('BEGIN')
        metadata = _metadata(db, profile)
        metadata.pop('_projection', None)
        yield metadata, _rows(db, profile['snapshot'])


def populate_projection(db, profile):
    with _pinned(profile) as path:
        return _populate_projection(db, profile, path)


def _populate_projection(db, profile, path):
    """Populate the private audio index without a Python/SQLite round trip per film.

    All reads are scoped to the requested run. Each batch ends its transaction so the
    scan writer can publish, and the caller revalidates the run before serving it.
    """
    with _connect(path=path) as source:
        metadata = _metadata(source, profile)
    tv = metadata['settings']['kind'] == 'tv'
    inline = metadata.get('_projection', {}).get('inline') is not False
    # A TV row belongs to at most one show and season. Keep those keys on the
    # row instead of copying every position twice into a membership table.
    extra = ''
    if tv:
        db.execute("""CREATE TABLE movie(pos INTEGER PRIMARY KEY, item TEXT, library, title, year, status,
                      langs, unknown, missing, n, signature, series_key, series_title,
                      season_key, season, number, series_poster, series_url, season_url)""")
        extra = """, series, coalesce(json_extract(payload,'$.seriesTitle'),''),
                   series || '/season/' || coalesce(season,'unknown'), season,
                   json_extract(payload,'$.episode'), json_extract(payload,'$.posterUrl'),
                   json_extract(payload,'$.seriesWebUrl'), json_extract(payload,'$.seasonWebUrl')"""
    else:
        db.execute("""CREATE TABLE movie(pos INTEGER PRIMARY KEY, item TEXT, library, title, year, status,
                      langs, unknown, missing, n, signature)""")
        db.execute("CREATE TABLE member(pos INTEGER, key TEXT, name, poster)")
    # Languages are normalized ISO codes. Extracting the compact JSON array
    # once avoids parsing the full payload again inside json_each for each code.
    fields = """, json_extract(payload,'$.season') season,
                'show/' || nullif(json_extract(payload,'$.seriesId'),'') series""" if tv else ''
    run = profile['snapshot']
    db.execute('ATTACH DATABASE ? AS saved', (Path(path).resolve().as_uri() + '?mode=ro',))
    try:
        end = db.execute('SELECT max(position) FROM saved.audio_movies WHERE run=?', (run,)).fetchone()[0]
        indexed = db.execute("SELECT 1 FROM saved.sqlite_master WHERE name='audio_fields'").fetchone()
        if indexed:
            key = _field_key(db, run, 'saved')
            indexed = db.execute('SELECT count(*) FROM saved.audio_fields WHERE run=?', (key,)).fetchone()[0] == (end or 0) + 1
        if not indexed:
            db.create_function('audio_json', 1, _row_json)
        # A long Plex URL can repeat thousands of times. Preserve nulls and
        # the exact source position selected by each independent first match.
        tv_fields = """, series, series_title, series || '/season/' || coalesce(season,'unknown'),
                       season, number,
                       CASE typeof(poster) WHEN 'text' THEN position ELSE poster END,
                       CASE typeof(series_url) WHEN 'text' THEN position ELSE series_url END,
                       CASE typeof(season_url) WHEN 'text' THEN position ELSE season_url END""" if tv else ''
        for start in range(0, (end or 0) + 1, BATCH_SIZE):
            args = (run, start, start + BATCH_SIZE)
            with db:
                if indexed:
                    db.execute(f"""INSERT INTO movie
                        SELECT position, 'item/' || media_id, library, title, year, status,
                               langs, unknown, missing, n, signature {tv_fields}
                        FROM saved.audio_fields f JOIN saved.audio_movies m USING(position)
                        WHERE f.run=? AND m.run=? AND position>=? AND position<?""", (key, *args))
                else:
                    db.execute(f"""
                    WITH decoded AS MATERIALIZED (
                        SELECT position, media_id, title, audio_json(payload) payload
                        FROM saved.audio_movies WHERE run=? AND position>=? AND position<?
                    )
                    INSERT INTO movie
                    SELECT position, 'item/' || media_id, json_extract(payload,'$.library'), title,
                           json_extract(payload,'$.year'), json_extract(payload,'$.status'),
                           ',' || codes || ',', json_extract(payload,'$.unknown') IS NOT NULL,
                           json_extract(payload,'$.missingPreferred'),
                           CASE WHEN versions IS NULL THEN json_array_length(json_extract(payload,'$.languages'))
                                ELSE (SELECT max(json_array_length(value,'$.languages')) FROM json_each(versions)) END,
                           CASE WHEN versions IS NULL THEN codes ELSE (
                               SELECT group_concat(signature,'|') FROM (
                                   SELECT DISTINCT replace(trim(json_extract(v.value,'$.languages'),'[]'),'"','') signature
                                   FROM json_each(versions) v ORDER BY signature
                               )
                               ) END {extra}
                    FROM (
                        SELECT *, replace(trim(json_extract(payload,'$.languages'),'[]'),'"','') codes,
                               nullif(json_extract(payload,'$.versions'),'[]') versions {fields}
                        FROM decoded
                    )""", args)
                if tv:
                    continue
                # Plex stores collections inline. Jellyfin and Emby store links separately.
                if inline:
                    db.execute("""
                        INSERT INTO member
                        SELECT m.position, 'collection/' || json_extract(c.value,'$.id'),
                               json_extract(c.value,'$.name'), json_extract(c.value,'$.posterUrl')
                        FROM saved.audio_movies m,
                             json_each(CASE WHEN typeof(m.payload)='text' THEN m.payload END,'$.collections') c
                        WHERE m.run=? AND m.position>=? AND m.position<?""", args)
                db.execute("""
                    INSERT INTO member
                    SELECT a.movie_position, 'collection/' || g.group_id, g.name, json_extract(g.payload,'$.posterUrl')
                    FROM saved.audio_members a JOIN saved.audio_groups g
                    ON g.run=a.run AND g.position=a.group_position AND g.complete=1
                    WHERE a.run=? AND a.movie_position>=? AND a.movie_position<?""", args)
    finally:
        db.execute('DETACH DATABASE saved')
    if tv:
        db.executescript("""
            CREATE INDEX by_show ON movie(coalesce(series_key,item),library);
            CREATE INDEX by_season ON movie(season_key);
            CREATE VIEW member AS
                SELECT pos,coalesce(series_key,item) AS key FROM movie WHERE series_key IS NOT NULL
                UNION ALL SELECT pos,season_key FROM movie WHERE season_key IS NOT NULL;
        """)
    return metadata


def _rows(db, run):
    for _, row in _positioned_rows(db, run):
        yield row


@contextmanager
def row_reader(profile, *, with_links=False):
    """Reuse the connection, releasing each read transaction before returning a batch."""
    with _pinned(profile) as path, _connect(path=path) as db:
        _metadata(db, profile)

        def fetch(positions):
            if not positions:
                return []
            if len(positions) > BATCH_SIZE:
                raise ValueError('Oversized audio read')
            if positions[-1] - positions[0] + 1 == len(positions) and all(
                    pos == positions[0] + i for i, pos in enumerate(positions)):
                source = _positioned_rows(db, profile['snapshot'], positions[0], positions[-1] + 1)
            else:
                source = _positioned_rows(db, profile['snapshot'], positions=positions)
            rows = dict(source)
            if len(rows) != len(set(positions)):
                raise sqlite3.DatabaseError('Incomplete audio snapshot')
            return [rows[pos] for pos in positions]

        def links(positions):
            key = _field_key(db, profile['snapshot'])
            rows = {}
            source = iter(positions)
            while batch := list(islice(source, BATCH_SIZE)):
                marks = ','.join('?' for _ in batch)
                for pos, *values in db.execute(f"""SELECT position,poster,series_url,season_url
                        FROM audio_fields WHERE run=? AND position IN ({marks})""", (key, *batch)):
                    rows[pos] = values
            if len(rows) != len(positions):
                raise sqlite3.DatabaseError('Incomplete audio links')
            return rows

        yield (fetch, links) if with_links else fetch


def _positioned_rows(db, run, start=0, stop=2**63 - 1, *, positions=None):
    if positions is None:
        condition = 'm.position>=? AND m.position<?'
        args = (start, stop)
    else:
        condition = 'm.position IN (' + ','.join('?' for _ in positions) + ')'
        args = positions
    last = row = None
    for position, payload, group in db.execute(f"""
        SELECT m.position, m.payload, g.payload FROM audio_movies m
        LEFT JOIN audio_members a ON a.run=m.run AND a.movie_position=m.position
        LEFT JOIN audio_groups g ON g.run=a.run AND g.position=a.group_position AND g.complete=1
        WHERE m.run=? AND {condition} ORDER BY m.position, a.group_position
    """, (run, *args)):
        if position != last:
            if row is not None:
                yield last, row
            row = json.loads(_row_json(payload))
            last = position
        if group:
            row['collections'].append(json.loads(group))
    if row is not None:
        yield last, row


def label(profile, key):
    kind, _, identity = key.partition('/')
    with _pinned(profile) as path, _connect(path=path) as db:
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
