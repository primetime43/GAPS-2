"""Indexed, independently compressed blocks for immutable history generations."""
import json
import zlib

VERSION = 2
MAX_ROWS = 128
MAX_BYTES = 256 * 1024


def write(source, target, expected):
    def blocks():
        batch = []
        size = count = 0
        for pos, payload in source.execute('SELECT pos,payload FROM records ORDER BY pos'):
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
        if count != expected:
            raise OSError('Incomplete history source')

    with target:
        target.execute('CREATE TABLE blocks (first INTEGER PRIMARY KEY, n INTEGER, data BLOB)')
        target.executemany('INSERT INTO blocks VALUES(?,?,?)', blocks())
        target.execute('PRAGMA user_version=2')


def _unpack(n, data):
    if n == 0:
        return [data]
    try:
        stream = zlib.decompressobj()
        rows = stream.decompress(data, MAX_BYTES + 1)
        if len(rows) > MAX_BYTES or not stream.eof or stream.unused_data:
            raise OSError('Invalid history block')
        items = rows.split(b'\n')
        if not 0 < n <= MAX_ROWS or len(items) != n:
            raise OSError('Incomplete history block')
        return items
    except zlib.error as exc:
        raise OSError('Damaged history block') from exc


def records(db, count):
    seen = 0
    for first, n, data in db.execute('SELECT first,n,data FROM blocks ORDER BY first'):
        if first != seen + 1:
            raise OSError('Invalid history order')
        for raw in _unpack(n, data):
            seen += 1
            yield json.loads(raw)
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
            items = _unpack(n, data)
        if not first <= pos < first + len(items):
            raise OSError('Missing history record')
        result[pos] = json.loads(items[pos - first])
    return result
