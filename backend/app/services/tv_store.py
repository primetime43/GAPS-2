"""Private, replayable series inventories and per-scan staging tables."""
import json
import weakref
from concurrent.futures import as_completed
from contextlib import closing

from app.services import movie_store


class Inventory(movie_store._Ordered):
    """Keep full browse fields once and project only the scan inputs."""
    fields = ('tmdbId', 'tvdbId', 'name', 'year', 'serverId', 'overview', 'posterUrl', 'imdbId')

    def __init__(self):
        self.db = movie_store.workspace()
        weakref.finalize(self, self.db.close)
        self.db.execute('CREATE TABLE shows (tmdbId, tvdbId, name, year, serverId, overview, posterUrl, imdbId)')
        self.db.execute('CREATE TABLE seen (id TEXT PRIMARY KEY) WITHOUT ROWID')
        self.count = 0

    def add(self, records):
        page = list(records)
        with self.db:
            movie_store.insert_batches(self.db, 'INSERT INTO seen',
                                       ((row['serverId'],) for row in page if row.get('serverId') is not None), 500)
            movie_store.insert_batches(self.db, 'INSERT INTO shows',
                                       (tuple(row.get(k) for k in self.fields) for row in page), 100)
        self.count += len(page)

    def __iter__(self):
        for row in self.db.execute('SELECT * FROM shows ORDER BY rowid'):
            yield dict(zip(self.fields, row))

    def seeds(self):
        for row in self.db.execute('SELECT tmdbId,tvdbId,name,year FROM shows ORDER BY rowid'):
            yield dict(zip(self.fields, row))

    def result(self):
        with self.db:
            self.db.execute('DROP TABLE seen')
        return dict(shows=self, tmdbIds=_Ids(self, 'tmdbId'), tvdbIds=_Ids(self, 'tvdbId'))


class _Ids(movie_store._Ordered):
    def __init__(self, shows, field):
        self.shows = shows
        self.query = f'SELECT {field} FROM shows WHERE {field} != 0'
        self.count = shows.db.execute(f'SELECT count(*) FROM ({self.query})').fetchone()[0]

    def __iter__(self):
        for value, in self.shows.db.execute(self.query + ' ORDER BY rowid'):
            yield value


def merge(cache, names, provider, include_unidentified):
    field = 'tmdbId' if provider == 'tmdb' else 'tvdbId'
    ids = movie_store.IdSet()
    with closing(movie_store.workspace()) as db:
        db.execute('CREATE TABLE seeds (identity UNIQUE, payload)')
        db.execute('CREATE TABLE sources (identity, library, UNIQUE(identity, library))')
        for name in dict.fromkeys(names):
            library = cache.get(name, {})
            ids.update(library.get(field + 's', ()))
            shows = library.get('shows', ())
            for page in movie_store.batches(shows.seeds() if isinstance(shows, Inventory) else shows):
                pairs = []
                for show in page:
                    key = show.get(field)
                    if not isinstance(key, int):
                        if not include_unidentified:
                            continue
                        key = json.dumps([show.get('name'), show.get('year')])
                    pairs.append((key, movie_store._encode(show)))
                with db:
                    movie_store.insert_batches(db, 'INSERT OR IGNORE INTO seeds', pairs, 250)
                    movie_store.insert_batches(db, 'INSERT OR IGNORE INTO sources', ((k, name) for k, _ in pairs), 250)

        def merged():
            previous = None
            for pos, payload, library in db.execute("""
                SELECT m.rowid, m.payload, s.library FROM seeds m
                JOIN sources s ON s.identity=m.identity ORDER BY m.rowid, s.rowid
            """):
                if previous != pos:
                    if previous is not None:
                        yield show
                    show = dict(json.loads(payload), libraries=[])
                    previous = pos
                show['libraries'].append(library)
            if previous is not None:
                yield show

        return movie_store.Rows(merged()), ids


def completed(pool, fn, items, active):
    """Bound both queued requests and completed responses, including on cancellation."""
    for batch in movie_store.batches(items, 64):
        if not active():
            return
        futures = {pool.submit(fn, item): item for item in batch}
        for future in as_completed(futures):
            if not active():
                for pending in futures:
                    pending.cancel()
                return
            yield futures.pop(future), future


class Results:
    def __init__(self, db):
        self.db = db
        db.execute('CREATE TABLE results (source TEXT, year TEXT, payload TEXT)')
        db.execute('CREATE TABLE failures (key PRIMARY KEY, message TEXT)')
        self.encode = json.JSONEncoder(separators=(',', ':')).encode

    def add(self, source, gaps):
        self.add_many((source, g) for g in gaps)

    def add_many(self, rows):
        movie_store.insert_payloads(self.db, 'INSERT INTO results',
                                   ((source, str(g.get('year', '')), self.encode(g)) for source, g in rows))

    def ordered(self):
        self.db.execute('CREATE INDEX result_order ON results(source,year)')
        return movie_store.Rows.from_encoded(self.db.execute(
            'SELECT payload FROM results ORDER BY source,year,rowid'))

    def problems(self):
        count = self.db.execute('SELECT count(*) FROM failures').fetchone()[0]
        return count, [r[0] for r in self.db.execute('SELECT message FROM failures ORDER BY key LIMIT 5')]
