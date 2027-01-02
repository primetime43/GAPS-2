"""Indexed, independently compressed blocks for immutable history generations."""
import json
import sqlite3
import zlib

VERSION = 2
MAX_ROWS = 128
MAX_BYTES = 256 * 1024


def write(source, target, expected):
    def posters():
        # Only an absent poster field requires hydration. Persist the verdict
        # rather than inflating the entire snapshot on every cold reopening.
        try:
            missing = source.execute(
                "SELECT 1 FROM records WHERE json_type(payload, '$.posterUrl') IS NULL LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError as error:
            if 'no such function' not in str(error):
                raise
            missing = True
        return not missing

    records = source.execute('SELECT pos,payload FROM records ORDER BY pos')
    _write_blocks(records, target, posters, expected)


def write_items(items, target, encode):
    """Compress incoming records directly, before acquiring the history lock."""
    known = True

    def records():
        nonlocal known
        for pos, item in enumerate(items, 1):
            known = known and 'posterUrl' in item
            yield pos, encode(item)

    return _write_blocks(records(), target, lambda: known)


def _write_blocks(records, target, posters, expected=None):
    count = 0

    def blocks():
        nonlocal count
        batch = []
        size = 0
        for pos, payload in records:
            raw = payload.encode('utf-8')
            if pos != count + 1:
                raise OSError('Incomplete history source')
            if batch and (len(batch) == MAX_ROWS or size + len(raw) + 1 > MAX_BYTES):
                yield count - len(batch) + 1, len(batch), zlib.compress(b'\n'.join(batch), 1)
                batch.clear()
                size = 0
            count += 1
            if len(raw) > MAX_BYTES:
                # One unusually large record stays raw. No unbounded inflate.
                yield count, 0, raw
            else:
                size += len(raw) + 1
                batch.append(raw)
        if batch:
            yield count - len(batch) + 1, len(batch), zlib.compress(b'\n'.join(batch), 1)
        if expected is not None and count != expected:
            raise OSError('Incomplete history source')

    with target:
        target.execute('CREATE TABLE blocks (first INTEGER PRIMARY KEY, n INTEGER, data BLOB)')
        target.executemany('INSERT INTO blocks VALUES(?,?,?)', blocks())
        target.execute('CREATE TABLE summary (total INTEGER, posters INTEGER)')
        target.execute('INSERT INTO summary VALUES (?,?)', (count, posters()))
        target.execute('PRAGMA user_version=2')
    return count


def _unpack(n, data):
    if n == 0:
        return data
    try:
        stream = zlib.decompressobj()
        rows = stream.decompress(data, MAX_BYTES + 1)
        if len(rows) > MAX_BYTES or not stream.eof or stream.unused_data:
            raise OSError('Invalid history block')
        if not 0 < n <= MAX_ROWS or rows.count(b'\n') != n - 1:
            raise OSError('Incomplete history block')
        return rows
    except zlib.error as exc:
        raise OSError('Damaged history block') from exc


def records(db, count):
    seen = 0
    decode = json.JSONDecoder().decode
    for first, n, data in db.execute('SELECT first,n,data FROM blocks ORDER BY first'):
        if first != seen + 1:
            raise OSError('Invalid history order')
        # A single JSON decoder call shares field names across this bounded block.
        raw = _unpack(n, data)
        if not n:
            yield json.loads(raw)
            seen += 1
            continue
        # JSON strings escape newlines. Replace the row boundaries in one
        # pass instead of allocating and joining up to 128 byte strings.
        items = decode('[' + raw.replace(b'\n', b',').decode('utf-8') + ']')
        if len(items) != n:
            raise OSError('Invalid history block contents')
        seen += len(items)
        yield from items
    if seen != count:
        raise OSError('Incomplete history')


def page(db, positions):
    """Fetch only touched blocks, without retaining an entire scan."""
    result = {}
    first, items = 0, []
    for pos in sorted(set(positions)):
        if pos < 1:
            raise OSError('Invalid history position')
        if pos >= first + len(items):
            block = db.execute('SELECT first,n,data FROM blocks WHERE first<=? ORDER BY first DESC LIMIT 1',
                               (pos,)).fetchone()
            if not block:
                raise OSError('Missing history block')
            first, n, data = block
            raw = _unpack(n, data)
            items = raw.split(b'\n') if n else [raw]
        if not first <= pos < first + len(items):
            raise OSError('Missing history record')
        result[pos] = json.loads(items[pos - first])
    return result
