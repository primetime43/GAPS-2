"""Private SQLite workspaces and immutable row sets for movie scans."""
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import weakref
from contextlib import closing, contextmanager
from functools import lru_cache
from itertools import chain, islice
from pathlib import Path
from uuid import uuid4

from app.services import history_blocks

BATCH = 500
_encode = json.JSONEncoder(separators=(',', ':')).encode
logger = logging.getLogger(__name__)


class InvalidHistory(OSError):
    """Confirmed malformed JSON, distinct from disk and permission failures."""


class _HistoryReader:
    """Read the legacy array of entries one gap at a time using the JSON decoder."""

    def __init__(self, source):
        self.source = source
        self.decoder = json.JSONDecoder()
        self.buffer = ''
        self.pos = 0

    def _fill(self):
        chunk = self.source.read(65536)
        self.buffer = self.buffer[self.pos:] + chunk
        self.pos = 0
        return bool(chunk)

    def _peek(self):
        while True:
            while self.pos < len(self.buffer):
                if self.buffer[self.pos] not in ' \t\r\n':
                    return self.buffer[self.pos]
                self.pos += 1
            if not self._fill():
                return ''

    def _expect(self, token):
        if self._peek() != token:
            raise InvalidHistory('Invalid scan history delimiter')
        self.pos += 1

    def _value(self):
        self._peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.pos)
            except json.JSONDecodeError as error:
                if not self._fill():
                    raise InvalidHistory('Incomplete scan history value') from error
                continue
            # A number can end at the buffer boundary or just before an
            # incomplete fractional part. Require a delimiter before accepting.
            if end < len(self.buffer) and self.buffer[end] in ' \t\r\n,]}:':
                self.pos = end
                return value
            if end < len(self.buffer) and self.buffer[end] not in '.eE':
                raise InvalidHistory('Invalid scan history value')
            if not self._fill():
                raise InvalidHistory('Incomplete scan history')

    def _array(self, read):
        self._expect('[')
        if self._peek() != ']':
            while True:
                yield read()
                if self._peek() != ',':
                    break
                self.pos += 1
        self._expect(']')

    def _skip(self):
        token = self._peek()
        if token == '[':
            for _ in self._array(self._skip):
                pass
        elif token == '{':
            for _ in self.object_keys():
                pass
        else:
            self._value()

    def object_keys(self):
        """Inspect the old multi-server episode map without materializing its shows."""
        self._expect('{')
        if self._peek() != '}':
            while True:
                name = self._value()
                if not isinstance(name, str):
                    raise InvalidHistory('Invalid result key')
                self._expect(':')
                yield name
                self._skip()
                if self._peek() != ',':
                    break
                self.pos += 1
        self._expect('}')

    def _gap(self):
        value = self._value()
        if not isinstance(value, dict):
            raise InvalidHistory('Invalid legacy gap')
        return value

    def _entry(self, fields=('gaps',)):
        self._expect('{')
        entry = {}
        if self._peek() != '}':
            while True:
                name = self._value()
                if not isinstance(name, str) or name in entry:
                    raise InvalidHistory('Invalid history field')
                self._expect(':')
                if name in fields and self._peek() == '[':
                    entry[name] = Rows(self._array(self._gap if name != 'owned_keys' else self._value))
                elif name == 'last_verified' and self._peek() == '{':
                    entry[name] = self._entry(fields)
                else:
                    entry[name] = self._value()
                    if name == 'gaps' and entry[name] is not None:
                        raise InvalidHistory('Invalid history gaps')
                if self._peek() != ',':
                    break
                self.pos += 1
        self._expect('}')
        return entry

    def read(self):
        entries = list(self._array(self._entry))
        if self._peek():
            raise OSError('Trailing scan history data')
        return entries


def read_legacy_result(path, fields):
    """Keep the original file authoritative until every row and delimiter was read."""
    with path.open(encoding='utf-8') as source:
        reader = _HistoryReader(source)
        result = reader._entry(fields)
        if reader._peek():
            raise InvalidHistory('Trailing scan data')
        return result


def legacy_episodes(path):
    with path.open(encoding='utf-8') as source:
        reader = _HistoryReader(source)
        reader._expect('{')
        seen = set()
        if reader._peek() != '}':
            while True:
                scope = reader._value()
                if not isinstance(scope, str) or not re.fullmatch('[a-f0-9]{64}', scope) or scope in seen:
                    raise InvalidHistory('Invalid or duplicate episode scope')
                seen.add(scope)
                reader._expect(':')
                result = reader._entry(('shows', 'uncheckedDetails'))
                if not isinstance(result.get('shows'), Rows):
                    raise InvalidHistory('Missing episode rows')
                yield scope, result
                if reader._peek() != ',':
                    break
                reader.pos += 1
        reader._expect('}')
        if reader._peek():
            raise InvalidHistory('Trailing episode data')


def episode_scopes(path):
    with path.open(encoding='utf-8') as source:
        reader = _HistoryReader(source)
        yield from reader.object_keys()
        if reader._peek():
            raise InvalidHistory('Trailing episode data')


def import_history(folder, key, path, write):
    # Publish only after validating the entire source. Keep the legacy file
    # untouched for rollback and retry after an interrupted import.
    try:
        with open(path, encoding='utf-8') as source:
            entries = _HistoryReader(source).read()
    except UnicodeError as error:
        raise InvalidHistory('Invalid history encoding') from error
    except (ValueError, sqlite3.Error) as error:
        raise OSError('Cannot import scan history') from error
    if has_rows(entries):
        return decode(folder, key, publish(folder, key, entries, write))
    return entries


def batches(items, size=BATCH):
    iterator = iter(items)
    while batch := list(islice(iterator, size)):
        yield batch


def insert_batches(db, statement, records, size):
    """Bind several rows per SQLite call. Only fixed SQL prefixes come from callers."""
    for batch in batches(records, size):
        row = '(' + ','.join('?' for _ in batch[0]) + ')'
        db.execute(statement + ' VALUES ' + ','.join([row] * len(batch)),
                   tuple(chain.from_iterable(batch)))


def insert_payloads(db, statement, records):
    """Insert ordered rows ending in encoded JSON, even for very large collections."""
    pending = []
    size = 0
    for row in records:
        # A long synopsis must not turn a fixed row batch into a memory spike.
        length = len(row[-1])
        if pending and (len(pending) == 64 or size + length > 128 * 1024):
            insert_batches(db, statement, pending, 64)
            pending.clear()
            size = 0
        pending.append(row)
        size += length
    if pending:
        insert_batches(db, statement, pending, 64)


def workspace():
    # The request prepares inventory and hands it off to the worker. After
    # publication all users of the same workspace are readers.
    db = sqlite3.connect('', check_same_thread=False)
    # Each simultaneous scan owns several private connections. Keep their
    # page caches small and let the filesystem share reclaimable pages.
    db.execute('PRAGMA cache_size=-512')
    db.execute('PRAGMA temp_store=FILE')
    return db


class _Ordered:
    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if index < 0:
            index += self.count
        if not 0 <= index < self.count:
            raise IndexError(index)
        return next(islice(self, index, None))

    def __eq__(self, other):
        if self is other:
            return True
        return isinstance(other, (_Ordered, list)) and len(self) == len(other) and all(
            a == b for a, b in zip(self, other)
        )


class Rows(_Ordered):
    """Ordered JSON records, one per row. Only the current batch is decoded."""

    def __init__(self, iterable=()):
        self.db = workspace()
        weakref.finalize(self, self.db.close)
        self.db.execute('CREATE TABLE records (pos INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
        self.count = 0
        self.path = None
        self._compact = False
        self.extend(iterable)

    def extend(self, items):
        pending = []
        size = 0
        for item in items:
            payload = _encode(item)
            pending.append((payload,))
            size += len(payload)
            if len(pending) >= BATCH or size >= 512 * 1024:
                self._append_encoded(pending)
                pending.clear()
                size = 0
        if pending:
            self._append_encoded(pending)

    def _append_encoded(self, batch):
        with self.db:
            insert_batches(self.db, 'INSERT INTO records(payload)', batch, 100)
        # Only private, contiguous records written by extend() qualify. Sorted
        # views and large payloads keep the one-record-at-a-time reader.
        self._compact = (self.count == 0 or self._compact) and all(len(row[0]) <= 2048 for row in batch)
        self.count += len(batch)

    @classmethod
    def from_encoded(cls, records):
        """Copy an ordered stream of single-column JSON rows without re-encoding."""
        rows = cls()
        with rows.db:
            insert_payloads(rows.db, 'INSERT INTO records(payload)', records)
        rows.count = rows.db.total_changes
        return rows

    @contextmanager
    def _reading(self, export=False):
        # Published readers share a Rows instance per immutable generation.
        # Lock only the reference count, never hydration or the HTTP stream.
        if not self.path.name.startswith('scan_history'):
            yield
            return
        with self._reader_lock:
            self._active += 1
            self._discard |= export
        try:
            yield
        finally:
            with self._reader_lock:
                self._active -= 1
                if not self._active and self._discard:
                    self._discard = False
                    _release_history_cache(self.path)

    def __iter__(self):
        return self.iter_records()

    def iter_records(self, *, export=False):
        if self.path is None:
            yield from self._read(self.db)
        else:
            with self._reading(export), closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if version == history_blocks.VERSION:
                    yield from history_blocks.records(db, self.count)
                    return
                if version != 1:
                    raise OSError('Unsupported movie result format')
                yield from self._read(db)

    def page_by_position(self, positions):
        """Read one bounded window of an immutable published scan, keyed by 1-based position."""
        if not positions:
            return {}

        def read(db):
            marks = ','.join('?' for _ in positions)
            records = db.execute(f'SELECT pos,payload FROM records WHERE pos IN ({marks})', positions)
            result = {pos: json.loads(payload) for pos, payload in records}
            if len(result) != len(set(positions)):
                raise OSError('Incomplete movie result')
            return result

        if self.path is None:
            return read(self.db)
        with self._reading(), closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == history_blocks.VERSION:
                return history_blocks.page(db, positions)
            if version != 1:
                raise OSError('Unsupported movie result format')
            return read(db)

    def has_stored_posters(self):
        """Only immutable histories can safely use a separate preflight read."""
        if self.path is None:
            return False
        stat = self.path.stat()
        with self._reading():
            return self._poster_check(self.path, self.count, stat.st_mtime_ns, stat.st_size)

    @staticmethod
    @lru_cache(maxsize=64)
    def _poster_check(path, count_expected, modified_ns, size):
        # A published generation has a unique path. Keep only the preflight
        # verdict, never a Rows object that would pin a retired history.
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == history_blocks.VERSION:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary'").fetchone():
                    summary = db.execute('SELECT total,posters FROM summary').fetchone()
                    if not summary or summary[0] != count_expected:
                        raise OSError('Invalid history summary')
                    return bool(summary[1])
                return all('posterUrl' in item for item in history_blocks.records(db, count_expected))
            if version != 1:
                raise OSError('Unsupported movie result format')
            try:
                # A JSON null means artwork was checked. Only an absent field
                # requires recovery before sending the response.
                count, first, last, known = db.execute("""
                    SELECT count(*), min(pos), max(pos), count(json_type(payload, '$.posterUrl'))
                    FROM records
                """).fetchone()
            except sqlite3.OperationalError as error:
                if 'no such function' in str(error):
                    return False
                raise
            if count != count_expected or (count and (first != 1 or last != count)):
                raise OSError('Incomplete movie result')
            return known == count

    def _read(self, db):
        seen = 0
        decode = json.JSONDecoder().decode
        if self.path is None and self._compact and self.count >= 128:
            # One SQLite step and JSON parse per bounded range. The compact
            # encoder escapes non-ASCII, so each range holds at most 256 KiB
            # of payload. Retain the position and count checks on every pass.
            if db.execute('SELECT count(*) FROM records').fetchone()[0] != self.count:
                raise OSError('Incomplete movie result')
            while seen < self.count:
                end = min(seen + 128, self.count)
                payload, count = db.execute("""
                    SELECT group_concat(payload), count(*) FROM (
                        SELECT payload FROM records WHERE pos>? AND pos<=? ORDER BY pos
                    )
                """, (seen, end)).fetchone()
                if count != end - seen or payload is None:
                    raise OSError('Invalid movie row order')
                values = decode('[' + payload + ']')
                if len(values) != count:
                    raise OSError('Incomplete movie result')
                yield from values
                seen = end
            return
        for pos, payload in db.execute('SELECT pos, payload FROM records ORDER BY pos'):
            seen += 1
            if pos != seen:
                raise OSError('Invalid movie row order')
            yield decode(payload)
        if seen != self.count:
            raise OSError('Incomplete movie result')


class HistoryRows(Rows):
    """Immutable compressed workspace for one new history entry."""

    def __init__(self, items):
        self.db = workspace()
        weakref.finalize(self, self.db.close)
        self.path = None
        self.count = history_blocks.write_items(items, self.db, _encode)

    def iter_records(self, *, export=False):
        yield from history_blocks.records(self.db, self.count)

    def page_by_position(self, positions):
        return history_blocks.page(self.db, positions) if positions else {}

    def extend(self, items):
        raise TypeError('History workspaces are immutable')


class PageGuard:
    """Detect cyclic pages without retaining the inventory in Python."""

    def __init__(self):
        self.seen = IdSet()

    def check(self, identities):
        fingerprint = hashlib.sha256(_encode(list(identities)).encode()).digest()
        if fingerprint in self.seen:
            raise ValueError('Media server repeated an inventory page.')
        self.seen.update([fingerprint])


class IdSet:
    def __init__(self, values=()):
        self.db = workspace()
        self.close = weakref.finalize(self, self.db.close)
        self.db.execute('CREATE TABLE ids (id PRIMARY KEY) WITHOUT ROWID')
        self.update(values)

    def update(self, values):
        for page in batches(values):
            with self.db:
                insert_batches(self.db, 'INSERT OR IGNORE INTO ids', ((value,) for value in page), BATCH)

    def matching(self, values):
        result = set()
        for batch in batches(values):
            marks = ','.join('?' for _ in batch)
            result.update(row[0] for row in self.db.execute(f'SELECT id FROM ids WHERE id IN ({marks})', batch))
        return result

    def __bool__(self):
        return self.db.execute('SELECT 1 FROM ids LIMIT 1').fetchone() is not None

    def __contains__(self, value):
        return self.db.execute('SELECT 1 FROM ids WHERE id=?', (value,)).fetchone() is not None

    def __len__(self):
        return self.db.execute('SELECT count(*) FROM ids').fetchone()[0]

    def __iter__(self):
        for row in self.db.execute('SELECT id FROM ids'):
            yield row[0]

    def __eq__(self, other):
        return isinstance(other, (set, IdSet)) and len(self) == len(other) and all(x in self for x in other)


def title_keys(movies):
    for movie in movies:
        title = (movie.get('name') or '').strip().lower()
        if title:
            yield f"{title}|{movie.get('year') or ''}"


class Ownership:
    """Probe the selected library indexes without merging them on every recommendation."""

    def __init__(self, cache, names):
        self.indexes = []
        for name in dict.fromkeys(names):
            library = cache.get(name, {})
            movies = library.get('movies', ())
            if isinstance(movies, Inventory):
                self.indexes.append(movies.ownership)
            else:
                index = IdSet(library.get('tmdbIds', ()))
                index.update(title_keys(movies))
                self.indexes.append(index)

    def __contains__(self, value):
        return any(value in index for index in self.indexes)


class Inventory(_Ordered):
    """Keep browse metadata on disk and project only the four scan fields."""
    fields = ('tmdbId', 'imdbId', 'name', 'year', 'overview', 'posterUrl', 'tvdbId')

    def __init__(self):
        self.db = workspace()
        weakref.finalize(self, self.db.close)
        self.ownership = IdSet()
        self.count = 0
        self.db.execute('CREATE TABLE movies (tmdbId, imdbId, name, year, overview, posterUrl, tvdbId)')
        self.db.execute('CREATE TABLE seen (id TEXT PRIMARY KEY) WITHOUT ROWID')

    def __iter__(self):
        for row in self.db.execute('SELECT * FROM movies ORDER BY rowid'):
            yield dict(zip(self.fields, row))

    def seeds(self):
        for row in self.db.execute('SELECT tmdbId, imdbId, name, year FROM movies ORDER BY rowid'):
            yield dict(zip(self.fields, row))

    def add(self, page, identify, convert):
        records = [convert(item) for item in page]
        with self.db:
            insert_batches(self.db, 'INSERT INTO seen',
                           ((key,) for key in map(identify, page) if key is not None), BATCH)
            insert_batches(self.db, 'INSERT INTO movies',
                           (tuple(row.get(k) for k in self.fields) for row in records), 100)
        self.ownership.update(row['tmdbId'] for row in records if row.get('tmdbId'))
        self.ownership.update(title_keys(records))
        self.count += len(records)

    def result(self):
        with self.db:
            self.db.execute('DROP TABLE seen')
        return {'movies': self, 'tmdbIds': _InventoryIds(self)}


class _InventoryIds(_Ordered):
    """Project IDs in original order including repeated editions."""

    def __init__(self, inventory):
        self.inventory = inventory
        self.count = inventory.db.execute('SELECT count(*) FROM movies WHERE tmdbId != 0').fetchone()[0]

    def __iter__(self):
        for mid, in self.inventory.db.execute('SELECT tmdbId FROM movies WHERE tmdbId != 0 ORDER BY rowid'):
            yield mid


def _single_library(items, name):
    """Keep only the identity index while streaming the first edition of each movie."""
    seen = IdSet()
    try:
        for page in batches(items.seeds() if isinstance(items, Inventory) else items):
            unique = {}
            for movie in page:
                identity = movie.get('tmdbId') or f"{movie.get('name')}|{movie.get('year')}"
                unique.setdefault(identity, movie)
            for key in seen.matching(unique):
                del unique[key]
            seen.update(unique)
            for movie in unique.values():
                seed = {k: movie[k] for k in ('tmdbId', 'imdbId', 'name', 'year') if k in movie}
                yield dict(seed, libraries=[name])
    finally:
        seen.close()


def merge(cache, names):
    """Deduplicate seeds in first-seen order and retain all source libraries."""
    movies = Rows()
    ids = IdSet()
    names = list(dict.fromkeys(names))
    if len(names) == 1:
        library = cache.get(names[0], {})
        ids.update(library.get('tmdbIds', ()))
        movies.extend(_single_library(library.get('movies', ()), names[0]))
        return movies, ids
    with closing(workspace()) as db:
        db.execute('CREATE TABLE seeds (identity UNIQUE, payload TEXT)')
        db.execute('CREATE TABLE sources (identity, library TEXT, UNIQUE(identity, library))')
        for name in names:
            library = cache.get(name, {})
            ids.update(library.get('tmdbIds', ()))
            items = library.get('movies', ())
            for page in batches(items.seeds() if isinstance(items, Inventory) else items):
                pairs = [(m.get('tmdbId') or f"{m.get('name')}|{m.get('year')}",
                          _encode({k: m[k] for k in ('tmdbId', 'imdbId', 'name', 'year') if k in m}))
                         for m in page]
                with db:
                    insert_batches(db, 'INSERT OR IGNORE INTO seeds', pairs, 250)
                    insert_batches(db, 'INSERT OR IGNORE INTO sources', ((k, name) for k, _ in pairs), 250)

        def merged():
            previous = None
            for pos, payload, library in db.execute("""
                SELECT m.rowid, m.payload, s.library FROM seeds m
                JOIN sources s ON s.identity=m.identity ORDER BY m.rowid, s.rowid
            """):
                if previous != pos:
                    if previous is not None:
                        yield movie
                    movie = dict(json.loads(payload), libraries=[])
                    previous = pos
                movie['libraries'].append(library)
            if previous is not None:
                yield movie

        movies.extend(merged())
    return movies, ids


# config_store holds its sidecar lock during publication and opening. A live
# reference pins the immutable file across a concurrent replacement or purge.
_readers = weakref.WeakValueDictionary()


@lru_cache(maxsize=256)
def _valid_header(path, size, modified_ns):
    # Published files are immutable. Recheck only when their identity changes.
    with path.open('rb') as stream:
        head = stream.read(32)
    page = int.from_bytes(head[16:18], 'big')
    pages = int.from_bytes(head[28:32], 'big')
    return head.startswith(b'SQLite format 3\0') and (65536 if page == 1 else page) * pages == size


class InvalidSnapshot(OSError):
    pass


def _open(path, count):
    try:
        stat = path.stat()
        size = stat.st_size
    except FileNotFoundError as error:
        raise InvalidSnapshot('Missing movie result') from error
    if type(count) is not int or count < 0:
        raise InvalidSnapshot('Invalid movie result reference')
    if size < 512 or size % 512 or not _valid_header(path, size, stat.st_mtime_ns):
        raise InvalidSnapshot('Truncated movie result')
    existing = _readers.get(path)
    if existing is not None:
        return existing
    rows = Rows.__new__(Rows)
    rows.db, rows.path, rows.count = None, path, count
    rows._reader_lock = threading.Lock()
    rows._active = 0
    rows._discard = False
    _readers[path] = rows
    return rows


_ARRAY_FIELDS = ('gaps', 'owned_keys', 'shows', 'uncheckedDetails')


def _map_arrays(data, transform):
    if isinstance(data, list):
        return [_map_arrays(entry, transform) for entry in data]
    if not isinstance(data, dict):
        return data
    result = dict(data)
    for field in _ARRAY_FIELDS:
        if field in result:
            result[field] = transform(result[field])
    if 'last_verified' in result:
        result['last_verified'] = _map_arrays(result['last_verified'], transform)
    return result


def has_rows(value):
    entries = value if isinstance(value, list) else (value,)
    return any(isinstance(entry, dict) and any(isinstance(entry.get(k), Rows) for k in _ARRAY_FIELDS)
               for entry in entries)


def _folder(folder, key):
    return Path(folder).resolve() / ('history' if key.startswith('scan_history') else 'results')


def _snapshot_path(folder, key, token, label=''):
    name = f'{key}.{label}{token}.sqlite3'
    new = _folder(folder, key) / name
    old = Path(folder).resolve() / name
    if not new.exists() and old.is_file():
        return old
    return new


def _history_label(entry):
    stamp = re.sub('[^0-9]', '', str(entry.get('timestamp', '')))[:14]
    media = 'tv' if entry.get('mediaType') == 'tv' else 'movies'
    provider = 'tvdb' if entry.get('provider') == 'tvdb' else 'tmdb'
    return f'{stamp}_{media}_{provider}.' if len(stamp) == 14 else ''


def decode(folder, key, data):
    def resolve(value):
        if not isinstance(value, dict) or 'movieRowsV1' not in value:
            return value
        token = value['movieRowsV1']
        if not isinstance(token, str) or not re.fullmatch('[a-f0-9]{32}', token):
            raise InvalidSnapshot('Invalid movie result id')
        label = value.get('label', '')
        if not isinstance(label, str) or not re.fullmatch(r'(?:[0-9]{14}_(?:movies|tv)_(?:tmdb|tvdb)\.)?', label):
            raise InvalidSnapshot('Invalid history label')
        return _open(_snapshot_path(folder, key, token, label), value.get('count'))

    if key.startswith('scan_history'):
        valid = []
        for entry in data:
            try:
                if not isinstance(entry, dict):
                    raise InvalidSnapshot('Invalid history entry')
                valid.append(_map_arrays(entry, resolve))
            except InvalidSnapshot:
                logger.warning('Skipping unusable history entry in %s', key, exc_info=True)
        return valid
    return _map_arrays(data, resolve)


def reclaim(root, key, data):
    keep = set()

    def pin(value):
        if isinstance(value, Rows):
            keep.add(value.path)

    _map_arrays(data, pin)
    purge(root, key, keep)


def recover_first_publications(root, is_scan):
    """Reclaim only explicitly marked, unpublished files, before any worker starts."""
    for folder in (root / 'history', root / 'results'):
        for marker in folder.glob('*.sqlite3.pending'):
            path = marker.with_suffix('')
            key = path.name.partition('.')[0]
            if not is_scan(key) or not _snapshot_name(key, path.name) or marker.is_symlink():
                continue
            try:
                # The process may have died after publishing either manifest.
                if not any((root / (key + suffix)).exists() for suffix in ('.v1.json', '.v1.mirror.json')):
                    Path(str(path) + '-journal').unlink(missing_ok=True)
                    path.unlink(missing_ok=True)
                marker.unlink()
            except OSError:
                logger.warning('First publication cleanup deferred for %s', key)


def compress_existing(folder, lock):
    """Upgrade immutable v1 histories outside the request and scheduler paths."""
    root = Path(folder).resolve() / 'history'
    for path in root.glob('scan_history*.sqlite3'):
        if not re.fullmatch(r'scan_history(?:_[a-f0-9]{64})?\.(?:[0-9]{14}_(?:movies|tv)_(?:tmdb|tvdb)\.)?'
                            r'[a-f0-9]{32}\.sqlite3', path.name) or path.is_symlink():
            continue
        temp = path.with_suffix('.packing')
        try:
            # One migration worker per data directory. No reader sees the temporary file.
            temp.unlink(missing_ok=True)
            Path(str(temp) + '-journal').unlink(missing_ok=True)
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source:
                if source.execute('PRAGMA user_version').fetchone()[0] != 1:
                    continue
                count = source.execute('SELECT count(*) FROM records').fetchone()[0]
                os.close(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                with closing(sqlite3.connect(temp)) as target:
                    target.execute('PRAGMA cache_size=-512')
                    history_blocks.write(source, target, count)
                    if target.execute('PRAGMA quick_check').fetchone() != ('ok',):
                        raise OSError('Invalid compressed archive')
                    for item, (payload,) in zip(history_blocks.records(target, count),
                                                source.execute('SELECT payload FROM records ORDER BY pos'),
                                                strict=True):
                        if item != json.loads(payload):
                            raise OSError('History content mismatch')
            with lock:
                # A concurrent publication may have evicted the old generation.
                if path.exists() and path not in _readers:
                    os.replace(temp, path)
                    _release_history_cache(path)
        except (OSError, sqlite3.Error, ValueError):
            logger.warning('History compression deferred for %s', path.name, exc_info=True)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                logger.warning('Cannot clean temporary archive %s', temp.name)


def _release_history_cache(path):
    """Let Linux reclaim cold history or incremental keys after SQLite synced them."""
    if not hasattr(os, 'posix_fadvise') or not hasattr(os, 'POSIX_FADV_DONTNEED'):
        return
    try:
        # Only before publication or after the last reader closes. Closing an
        # extra descriptor on a live database could release POSIX locks.
        with path.open('rb') as snapshot:
            if os.fstat(snapshot.fileno()).st_size >= 1024 * 1024:
                os.posix_fadvise(snapshot.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        # Advisory only, e.g. filesystems that do not support this hint.
        logger.debug('History cache hint unavailable', exc_info=True)


def publish(folder, key, data, write):
    root = _folder(folder, key)
    root.mkdir(exist_ok=True, mode=0o700)
    history = key.startswith('scan_history')
    labels = {id(item.get('gaps')): _history_label(item) for item in data
              if isinstance(item, dict)} if history else {}
    keep = set()
    created = []
    pending = []

    def save(rows):
        if not isinstance(rows, Rows):
            return rows
        if rows.path is None:
            token = uuid4().hex
            label = labels.get(id(rows), '')
            path = root / f'{key}.{label}{token}.sqlite3'
            # Until the first manifest exists, normal manifest-based reclamation
            # cannot discover an interrupted write. Mark only our own new file.
            if not (root.parent / (key + '.v1.json')).exists():
                marker = Path(str(path) + '.pending')
                marker.touch(mode=0o600, exist_ok=False)
                pending.append(marker)
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            created.append(path)
            with closing(sqlite3.connect(path)) as db:
                db.execute('PRAGMA cache_size=-512')
                if history and isinstance(rows, HistoryRows):
                    rows.db.backup(db)
                elif history:
                    history_blocks.write(rows.db, db, len(rows))
                else:
                    rows.db.backup(db)
                    count, first, last = db.execute('SELECT count(*), min(pos), max(pos) FROM records').fetchone()
                    if count != len(rows) or (count and (first != 1 or last != count)):
                        raise OSError('Incomplete movie result')
                    db.execute('PRAGMA user_version=1')
            # Only incremental scans need the owned keys. Keep the browsable
            # result hot and discard the separate fingerprint file's pages.
            if history or (isinstance(data, dict) and rows is data.get('owned_keys')):
                _release_history_cache(path)
        else:
            path = rows.path
            token = path.name.split('.')[-2]
            label = path.name[len(key)+1:-len(token)-8]
            if path != _snapshot_path(folder, key, token, label):
                raise OSError('Movie result belongs to another scope')
        keep.add(path)
        return {'movieRowsV1': token, 'count': len(rows), **({'label': label} if label else {})}

    try:
        manifest = _map_arrays(data, save)
        write(key + '.v1', manifest)
    except Exception as exc:
        # Only discard files created for this unpublished manifest. The old
        # generation and any concurrent readers still own their references.
        for path in created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning('Could not reclaim unpublished movie results')
        if isinstance(exc, sqlite3.Error):
            raise OSError('Unable to store movie results') from exc
        raise
    finally:
        for marker in pending:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                logger.warning('Could not remove publication marker for %s', key)
    purge(folder, key, keep)
    return manifest


def _snapshot_name(key, name):
    return re.fullmatch(re.escape(key) + r'\.(?:[0-9]{14}_(?:movies|tv)_(?:tmdb|tvdb)\.)?[0-9a-f]{32}\.sqlite3', name)


def _unlink_retired(path, identity):
    # Called by the last reader, potentially while the sidecar lock is held.
    # Never re-enter config_store or delete a replacement at the same path.
    try:
        if path in _readers or path.is_symlink() or not os.path.samestat(path.stat(), identity):
            return
        Path(str(path) + '-journal').unlink(missing_ok=True)
        path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning('Deferred cleanup of %s until the next scan or restart', path.name)


def purge(root, key, keep=()):
    # A partial scan may retain or republish a previous verified snapshot.
    # Disarm pending cleanup before releasing any of the publisher's references.
    for path in keep:
        retirement = getattr(_readers.get(path), '_retirement', None)
        if retirement is not None:
            retirement.detach()
    try:
        for path in _folder(root, key).glob(f'{key}.*.sqlite3'):
            if path in keep or not _snapshot_name(key, path.name) or path.is_symlink():
                continue
            reader = _readers.get(path)
            if reader is None:
                _unlink_retired(path, path.stat())
                continue
            retirement = getattr(reader, '_retirement', None)
            if retirement is None or not retirement.alive:
                reader._retirement = weakref.finalize(reader, _unlink_retired, path, path.stat())
                reader._retirement.atexit = False
    except OSError:
        logger.warning('Could not reclaim unused movie result files')
