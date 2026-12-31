"""Private work tables for a single completeness scan."""
import json
from bisect import bisect_right
from itertools import chain, groupby
from operator import itemgetter

from app.services import movie_store


def _insert(db, table, rows):
    """Bound the bind count and avoid stepping a statement per row in Python."""
    for batch in movie_store.batches(rows, 200):
        placeholders = '(' + ','.join('?' for _ in batch[0]) + ')'
        values = ','.join([placeholders] * len(batch))
        db.execute(f'INSERT INTO {table} VALUES {values}', tuple(chain.from_iterable(batch)))


class Ownership:
    """Merge overlapping ranges without expanding a server's IndexNumberEnd."""
    def __init__(self, ranges):
        self.seasons = {}
        for season, start, end in ranges:
            starts, ends = self.seasons.setdefault(season, ([], []))
            if ends and start <= ends[-1] + 1:
                ends[-1] = max(ends[-1], end)
            else:
                starts.append(start)
                ends.append(end)

    def __contains__(self, pair):
        season, number = pair
        if season not in self.seasons:
            return False
        starts, ends = self.seasons[season]
        i = bisect_right(starts, number) - 1
        return i >= 0 and number <= ends[i]


class Catalog:
    def __init__(self, db, *, check=lambda: None):
        self.check = check
        self.db = db
        db.executescript("""
            CREATE TABLE seen (id TEXT PRIMARY KEY) WITHOUT ROWID;
            CREATE TABLE ranges (server, season, start, end);
            CREATE INDEX by_server ON ranges(server, season);
            CREATE TABLE resolved (imdb PRIMARY KEY, tmdb);
            CREATE TABLE unchecked (id PRIMARY KEY) WITHOUT ROWID;
            CREATE TABLE titles (id UNIQUE);
            CREATE TABLE editions (id, library, name, year, UNIQUE(id, library));
            CREATE TABLE seeds (server, id, label, year);
            CREATE TABLE owned (id, library, season, start, end,
                                PRIMARY KEY(id, library, season, start, end)) WITHOUT ROWID;
            CREATE TABLE failures (detail);
        """)
        # Keep payloads in the result database from the start. Only sort keys
        # live in TEMP, which is not included in the published SQLite backup.
        self.rows = movie_store.Rows()
        self.rows.db.executescript("""
            ALTER TABLE records RENAME TO payloads;
            CREATE TEMP TABLE sort_keys (source INTEGER PRIMARY KEY, title, library);
        """)
        self.pending = []
        self.pending_bytes = 0

    def items(self, page):
        self.check()
        ids, ranges = [], []
        for item in page:
            if item.get('Id') is not None:
                ids.append((item['Id'],))
            if item.get('LocationType') == 'Virtual' or item.get('IsVirtualItem'):
                continue
            server = item.get('SeriesId')
            if not server:
                raise ValueError('Missing episode series ID')
            season = item.get('ParentIndexNumber')
            start = item.get('IndexNumber')
            end = item.get('IndexNumberEnd')
            if type(season) is not int or type(start) is not int:
                ranges.append((server, None, None, None))
            else:
                ranges.append((server, season, start, max(start, end) if type(end) is int else start))
        with self.db:
            _insert(self.db, 'seen', ids)
            _insert(self.db, 'ranges', ranges)

    def resolve(self, show, lookup):
        key = show.get('tmdbId')
        imdb = show.get('imdbId')
        if key or not imdb:
            return key
        cached = self.db.execute('SELECT tmdb FROM resolved WHERE imdb=?', (imdb,)).fetchone()
        if cached:
            return cached[0]
        self.check()
        key, _ = lookup(imdb_id=imdb)
        with self.db:
            self.db.execute('INSERT INTO resolved VALUES (?,?)', (imdb, key))
        return key

    def skip(self, key):
        self.db.execute('INSERT OR IGNORE INTO unchecked VALUES (?)', (json.dumps(key),))

    def library(self, name, shows, lookup):
        """Consume the inventory once and report whether this library returned shows."""
        db = self.db
        nonempty = False
        for page in movie_store.batches(shows):
            nonempty = True
            self.check()
            keys = [self.resolve(show, lookup) for show in page]
            seeds = []
            with db:
                for key, show in zip(keys, page):
                    server = show.get('serverId')
                    if not key or not server:
                        self.skip(key or server or (name, show['name'], show.get('year')))
                        continue
                    seeds.append((server, key, show['name'], show.get('year')))
                _insert(db, 'seeds', seeds)
        with db:
            # An invalid episode disqualifies its server edition, not every
            # edition of the same TMDB show.
            invalid = 'SELECT server FROM ranges WHERE season IS NULL'
            for key, in db.execute(f'SELECT DISTINCT id FROM seeds WHERE server IN ({invalid})'):
                self.skip(key)
            db.execute(f'DELETE FROM seeds WHERE server IN ({invalid})')
            db.execute('INSERT OR IGNORE INTO titles SELECT id FROM seeds ORDER BY rowid')
            db.execute('INSERT OR IGNORE INTO editions SELECT id,?,label,year FROM seeds ORDER BY rowid', (name,))
            db.execute("""
                INSERT OR IGNORE INTO owned
                SELECT s.id,?,r.season,r.start,r.end FROM seeds s JOIN ranges r ON r.server=s.server
            """, (name,))
            db.execute('DELETE FROM seeds')
            db.execute('DELETE FROM ranges')
            db.execute('DELETE FROM seen')
        return nonempty

    def ids(self):
        return (row[0] for row in self.db.execute('SELECT id FROM titles ORDER BY rowid'))

    def page(self, keys):
        marks = ','.join('?' for _ in keys)
        editions = {key: [] for key in keys}
        for key, library, name, year in self.db.execute(
            f'SELECT id,library,name,year FROM editions WHERE id IN ({marks}) ORDER BY rowid', keys
        ):
            editions[key].append((library, name, year))
        ranges = self.db.execute(f"""
            SELECT id,library,season,start,end FROM owned WHERE id IN ({marks})
            ORDER BY id,library,season,start
        """, keys)
        ownership = {pair: Ownership(row[2:] for row in group)
                     for pair, group in groupby(ranges, itemgetter(0, 1))}
        return editions, ownership

    def add(self, show):
        payload = movie_store._encode(show)
        self.rows.count += 1
        self.pending.append((self.rows.count, show['name'].casefold(), show['library'], payload))
        self.pending_bytes += len(payload)
        if len(self.pending) >= 128 or self.pending_bytes >= 512 * 1024:
            self.flush()

    def flush(self):
        with self.rows.db:
            _insert(self.rows.db, 'payloads', ((pos, payload) for pos, _, _, payload in self.pending))
            _insert(self.rows.db, 'sort_keys', (row[:3] for row in self.pending))
        self.pending.clear()
        self.pending_bytes = 0

    def ordered(self):
        # The v1 reader projects records(pos, payload) ordered by pos. Keep
        # the stable tie-breaker without a second copy of all episode JSON.
        self.flush()
        self.rows.db.executescript("""
            CREATE TABLE positions (pos INTEGER PRIMARY KEY, source INTEGER NOT NULL);
            INSERT INTO positions(source) SELECT source FROM sort_keys ORDER BY title,library,source;
            DROP TABLE sort_keys;
            CREATE VIEW records AS
                SELECT p.pos, r.payload FROM positions p JOIN payloads r ON r.pos=p.source;
        """)
        return self.rows
