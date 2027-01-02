"""Bounded, process-local SQLite indexes for immutable film and series results."""
import hashlib
import json
import re
import sqlite3
import threading
import uuid
import weakref
from collections import OrderedDict
from functools import lru_cache

from app.services import config_store, history_export, movie_store, scan_history
from app.services.audio_pages import sort_key
from app.services.media_servers import scan_scope
from app.services.storage_errors import use_projection

_indexes = OrderedDict()
_registry = threading.Lock()
_rules = threading.Lock()


class Expired(Exception):
    pass


def version(data):
    rows = data.get('gaps') or []
    return (data.get('completed_at'), tuple(data.get('libraries') or []),
            len(rows), str(getattr(rows, 'progress_origin', getattr(rows, 'path', None))))


def open_results(data, history=None, hydrate=None, single=False, series=None):
    key = (scan_scope.get(), history, uuid.uuid4().hex if single else version(data), series)
    with _registry:
        # A newer completed scan invalidates older live pages in this scope.
        # Requests already using an index keep their local reference.
        if not single and not history and data.get('completed_at'):
            for old in tuple(_indexes):
                if (old[:2] == key[:2] and old[3] == series and isinstance(old[2], tuple)
                        and (old[2][0] or '') < data['completed_at']):
                    del _indexes[old]
        index = _indexes.get(key)
        if index is None:
            index = _indexes[key] = ResultIndex(key)
        _indexes.move_to_end(key)
        if len(_indexes) > 4:
            _indexes.popitem(last=False)
    with index.lock:
        if index.db is None:
            index.build(data['gaps'], hydrate, data.get('libraries') or [])
        return dict(data, gaps=[], snapshotId=index.token, resultSize=index.size,
                    allOwned=index.all_owned)


def query(app, q):
    if (not isinstance(q, dict) or not isinstance(q.get('snapshotId'), str)
            or q.get('sort') not in ('default', 'rating', 'votes', 'name', 'year', 'missingCount')
            or q.get('direction') not in (None, 'asc', 'desc')
            or q.get('view') not in ('missing', 'owned', 'all')
            or q.get('display') not in ('table', 'cards')
            or q.get('ratingSource') not in ('tmdb', 'imdb')
            or any(type(q[k]) is int and abs(q[k]) > 2**63 - 1 for k in ('id', 'genre') if k in q)
            or type(q.get('page')) is not int or not 1 <= q['page'] <= 10**9
            or any(type(q.get(k)) is not bool for k in ('excluded', 'future', 'imdb'))
            or any(not isinstance(q.get(k), str) for k in
                   ('today', 'library', 'search', 'unknown', 'outside'))
            or any(type(q.get(k)) not in (int, float) or not 0 <= q[k] <= 10**10
                   for k in ('minRating', 'minVotes', 'year'))
            or (q.get('genre') is not None and type(q['genre']) is not int)
            or type(q.get('options', False)) is not bool
            or any(not isinstance(q.get(k, ''), str) for k in ('seriesPrefix', 'seriesYear', 'seriesGroup'))
            or q.get('format') not in (None, 'csv', 'xlsx')
            or q.get('action') not in (None, 'preview', 'apply')
            or (q.get('action') and (q.get('format') or not (
                isinstance(q.get('group'), str) ^ (type(q.get('id')) is int))))):
        raise ValueError('Invalid movie query')
    with _registry:
        index = next((i for i in _indexes.values() if i.token == q['snapshotId']
                      and i.key[0] == scan_scope.get()), None)
        if index is None or index.series != q.get('seriesProvider'):
            raise Expired
        _indexes.move_to_end(index.key)
    with use_projection(index):
        if index.db is None:
            raise Expired
        source = index.check(app)
        if index.series:
            q = dict(q, imdb=False, minRating=0, minVotes=0, genre=None, future=False,
                     ratingSource='tmdb')
        if q['imdb'] and not index.rated:
            index.ratings(app)
        ignored = config_store.get(index.rule_key, [])
        signature = hashlib.sha256(json.dumps([
            {k: v for k, v in q.items() if k not in ('page', 'format', 'action', 'signature')},
            ignored], sort_keys=True).encode()).hexdigest()
        index.select(q, ignored)
        if q.get('action'):
            return index.action(app, q, ignored, signature)
        result = index.export(q['format']) if q.get('format') else index.page(q, source)
        try:
            index.check(app)
        except Exception:
            if q.get('format'):
                result.close()
            raise
        return result


class ResultIndex:
    def __init__(self, key):
        self.key = key
        self.series = key[3]
        self.id_field = 'tvdbId' if self.series == 'tvdb' else 'tmdbId'
        self.rule_key = {None: 'ignored_movies', 'tmdb': 'ignored_tmdb_shows',
                         'tvdb': 'ignored_shows'}[self.series]
        self.token = uuid.uuid4().hex
        self.lock = threading.Lock()
        self.db = self.selection = None
        self.rated = False

    def check(self, app):
        _, history, stamp, series = self.key
        if history:
            entry = scan_history.get_by_id(history)
            if not entry:
                raise Expired
            rows = entry.get('gaps')
            if self.direct and getattr(rows, 'path', None) != self.history_path:
                raise Expired
            return rows
        elif isinstance(stamp, tuple):
            snapshot = (app.tmdb_service.last_completed_tv_scan if series == 'tmdb' else
                        app.tvdb_service.last_completed_scan if series == 'tvdb' else
                        app.tmdb_service.last_completed_scan)
            if version(snapshot) != stamp:
                raise Expired
            return snapshot.get('gaps')

    def series_group(self, item):
        group = item.get('franchiseName') or None
        if self.series == 'tmdb':
            source = item.get('recommendationSource')
            if not source and group and group.startswith('Recommended from '):
                source = group[len('Recommended from '):]
            group = source or None
        return group

    @staticmethod
    def series_date(year, aired):
        aired = (aired or '')[:10]
        year = str(year or '')[:4]
        filter_year = year or aired[:4]
        # Unknown dates stay visible. A partial year only hides later years.
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', aired):
            aired = (year if re.fullmatch('[0-9]{4}', year) else '0000') + '-01-01'
        return aired, filter_year

    def build(self, rows, hydrate, scanned):
        self.rated = False
        self.selection = None
        db = movie_store.workspace()
        db.row_factory = sqlite3.Row
        # Reacquire the immutable rows via check() for each request. Keeping a
        # reader here would pin obsolete scans until the index was evicted.
        # Only a published scan_history file can be reacquired by entry ID.
        path = getattr(rows, 'path', None)
        self.history_path = (path if self.key[1] and hydrate and path
                             and path.name.startswith('scan_history') else None)
        self.direct = (isinstance(rows, movie_store.Rows) and isinstance(self.key[2], tuple)
                       and (self.history_path is not None or (not hydrate and not self.key[1])))
        self.origins = None
        self.rules = None
        encode_array = lru_cache(maxsize=256)(json.dumps)
        db.create_function('sortkey', 1, sort_key)
        db.execute("""CREATE TABLE movies(pos INTEGER PRIMARY KEY, id INTEGER, payload TEXT,
                    title TEXT, collection TEXT, titleFold TEXT, groupFold TEXT,
                    yearText TEXT, filterYear TEXT, owned INTEGER, yr INTEGER, released TEXT,
                    genres TEXT, libs TEXT, rating REAL, votes INTEGER, imdbId TEXT,
                    imdbRating REAL, imdbVotes INTEGER, orphan INTEGER DEFAULT 0)""")
        genres, libraries = set(), set()
        with db:
            if self.series:
                self.build_series(db, rows, hydrate, libraries)
            else:
                for batch in movie_store.batches(rows):
                    hydrated = hydrate(batch) if hydrate else batch
                    values = []
                    for original, item in zip(batch, hydrated, strict=True):
                        ids, libs = item.get('genreIds') or [], item.get('libraries') or []
                        genres.update(ids)
                        libraries.update(libs)
                        title = item.get('name') or ''
                        group = item.get('collectionName') or None
                        payload = self.payload(original, item)
                        values.append((item.get(self.id_field), payload, title, group, title.lower(),
                                       group.lower() if group else None, str(item.get('year') or ''),
                                       bool(item.get('owned')), item.get('year'), item.get('releaseDate') or None,
                                       encode_array(tuple(ids)), encode_array(tuple(libs)),
                                       item.get('voteAverage'), item.get('voteCount')))
                    movie_store.insert_batches(db, """INSERT INTO movies(id,payload,title,collection,titleFold,
                        groupFold,yearText,owned,yr,released,genres,libs,rating,votes)""", values, 64)
            db.execute('UPDATE movies SET yr=NULL WHERE CAST(yr AS INTEGER)<=0')
            db.execute('CREATE TABLE ignored(id INTEGER PRIMARY KEY)')
        self.size, self.all_owned = db.execute('SELECT count(*),min(owned) FROM movies').fetchone()
        if self.series and libraries:
            libraries.update(scanned)
        self.genres, self.libraries = sorted(genres), sorted(libraries)
        self.db = db
        weakref.finalize(self, db.close)

    def payload(self, original, item):
        # Hydrators return the original object on cache misses and a new
        # dictionary on hits. Freeze only the enriched display fields.
        if self.direct and item is original:
            return None
        return json.dumps(item, ensure_ascii=False)

    def build_series(self, db, rows, hydrate, libraries):
        # Keep the vocabulary on disk. Only the four-digit years and small
        # working sets of repeated dates and library combinations live in Python.
        self.years = set()
        db.execute('CREATE TABLE library_sets(libs TEXT PRIMARY KEY) WITHOUT ROWID')
        dates = lru_cache(maxsize=512)(self.series_date)

        @lru_cache(maxsize=256)
        def library_set(names):
            libraries.update(names)
            encoded = json.dumps(names)
            db.execute('INSERT OR IGNORE INTO library_sets VALUES(?)', (encoded,))
            return encoded

        for batch in movie_store.batches(rows):
            hydrated = hydrate(batch) if hydrate else batch
            values = []
            for original, item in zip(batch, hydrated, strict=True):
                title = item.get('name') or ''
                group = self.series_group(item)
                year = item.get('year')
                released, filter_year = dates(year, item.get('releaseDate'))
                if len(filter_year) == 4 and filter_year.isascii() and filter_year.isdigit():
                    self.years.add(filter_year)
                payload = self.payload(original, item)
                values.append((item.get(self.id_field), payload, title, group, title.lower(),
                               group.lower() if group else None, str(year or ''), filter_year,
                               bool(item.get('owned')), year, released, library_set(tuple(item.get('libraries') or ()))))
            movie_store.insert_batches(db, """INSERT INTO movies(id,payload,title,collection,titleFold,
                groupFold,yearText,filterYear,owned,yr,released,libs)""", values, 64)
        self.years = sorted(self.years, reverse=True)

    def ratings(self, app):
        with self.db:
            self.db.execute('CREATE INDEX IF NOT EXISTS by_id ON movies(id)')
            ids = self.db.execute('SELECT DISTINCT id FROM movies WHERE NOT orphan')
            for batch in movie_store.batches(ids):
                keys = [r[0] for r in batch]
                links = app.tmdb_service.get_imdb_ids(keys)
                ratings = app.imdb_service.get_ratings([i for i in links if i])
                self.db.executemany('UPDATE movies SET imdbId=?,imdbRating=?,imdbVotes=? WHERE id=?',
                                    ((i, ratings[i]['aggregateRating'], ratings[i]['voteCount'], k)
                                     for k, i in zip(keys, links) if i in ratings))
        self.rated = True
        self.selection = None

    def series_filters(self, params):
        # Only values are supplied by the request. Match the raw source before
        # constructing a translated display label for each surviving row.
        clauses = []
        year = params['seriesYear']
        if year:
            if re.fullmatch('[0-9]{4}', year) and year not in self.years:
                return '0'
            clauses.append('filterYear=:seriesYear')
        group = params['seriesGroup']
        if group:
            prefix = params['prefix']
            params['rawGroup'] = group[len(prefix):] if group.startswith(prefix) else None
            clauses.append("""((NOT orphan AND collection=:rawGroup)
                            OR (collection IS NULL AND :seriesGroup=:unknown)
                            OR (orphan AND collection=:seriesGroup))""")
        if params['library']:
            # Evaluate membership once per distinct library combination.
            clauses.append("""libs IN (SELECT libs FROM library_sets
                            WHERE :library IN (SELECT value FROM json_each(libs)))""")
        return ' AND '.join(clauses) or '1'

    def select(self, q, ignored):
        key = ({k: v for k, v in q.items() if k not in
                ('page', 'format', 'action', 'signature', 'id', 'group', 'options')}, tuple(ignored))
        if self.selection == key:
            return
        self.selection = None
        db = self.db
        params = dict(q, search=q['search'].strip().lower(), genre=q.get('genre'),
                      fallback=q['unknown'].lower(), useImdb=q['ratingSource'] == 'imdb')
        prefix = q.get('seriesPrefix', '') if self.series == 'tmdb' else ''
        params.update(prefix=prefix, foldedPrefix=prefix.lower(),
                      seriesYear=q.get('seriesYear', ''), seriesGroup=q.get('seriesGroup', ''))
        rules = (key[1], q['outside'])
        scope = (rules, q['unknown'], q['library'], q.get('genre'), q['today'], q['year'],
                 q['future'], q['view'], q['excluded'], prefix, params['seriesYear'], params['seriesGroup'])
        # First positions before search and rating filters determine card order
        # and break ties between equivalent group sort keys in the table.
        preserve = bool(params['search']) and q['sort'] in ('default', 'missingCount')
        seed = (not params['search'] and not q['minRating'] and not q['minVotes']
                and self.origins != scope)
        if self.series:
            filters = self.series_filters(params)
        else:
            clauses = []
            if params['library']:
                clauses.append(':library IN (SELECT value FROM json_each(libs))')
            if params['genre'] is not None:
                clauses.append("""(:genre IN (SELECT value FROM json_each(genres))
                                OR (genres='[]' AND id IN ignored))""")
            filters = ' AND '.join(clauses) or '1'
        base = """WITH base AS (
                SELECT pos,id,owned,CASE WHEN orphan THEN collection ELSE coalesce(:prefix||collection,:unknown) END AS grp,
                    {excluded} AS excluded,
                    coalesce(released>:today,yr>:year,1) AS future,
                    CASE WHEN NOT :useImdb THEN rating WHEN :imdb THEN imdbRating END AS score,
                    CASE WHEN NOT :useImdb THEN votes WHEN :imdb THEN imdbVotes END AS weight
                FROM movies WHERE {search}
                AND {filters}
            ), scoped AS (
                SELECT *, (excluded=:excluded AND (excluded OR :view='all' OR owned=(:view='owned'))) AS active
                FROM base WHERE excluded OR owned OR :future OR NOT future
            ) """
        excluded = 'id IN ignored' if ignored else '0'
        folded = ':foldedPrefix||groupFold' if prefix else 'groupFold'
        search = ('(instr(titleFold,:search) OR instr(CASE WHEN orphan THEN groupFold ELSE '
                  f'coalesce({folded},:fallback) END,:search))'
                  if params['search'] else '1')
        with db:
            if self.rules != rules:
                self.rules = None
                if ignored:
                    db.execute('CREATE INDEX IF NOT EXISTS by_id ON movies(id)')
                db.execute('DELETE FROM ignored')
                db.execute('DELETE FROM movies WHERE pos>?', (self.size,))
                db.executemany('INSERT OR IGNORE INTO ignored VALUES(?)', ((i,) for i in ignored))
                db.execute("""INSERT INTO movies(id,title,collection,titleFold,groupFold,owned,genres,libs,orphan)
                           SELECT id,:label||id,:outside,lower(:label)||id,:folded,0,'[]','[]',1 FROM ignored
                           WHERE NOT EXISTS (SELECT 1 FROM movies m WHERE m.id=ignored.id)""",
                           dict(params, folded=q['outside'].lower(),
                                label='TheTVDB #' if self.series == 'tvdb' else 'TMDB #'))
            if self.series:
                db.execute('DROP VIEW IF EXISTS ordered')
            for table in ('matches', 'groupset', 'positions' if self.series else 'ordered'):
                db.execute('DROP TABLE IF EXISTS ' + table)
            if preserve and self.origins != scope:
                self.origins = None
                db.execute('DROP TABLE IF EXISTS origins')
                db.execute('CREATE TABLE origins AS ' + base.format(filters=filters, excluded=excluded, search='1') +
                           'SELECT grp,min(pos) AS firstPos FROM scoped WHERE active GROUP BY grp', params)
                db.execute('CREATE UNIQUE INDEX origin_group ON origins(grp)')
            db.execute('CREATE TABLE matches AS ' + base.format(filters=filters, excluded=excluded, search=search) + """
                SELECT pos,id,owned,grp,excluded,score,weight,active,
                    (owned OR future OR ((score IS NULL OR score>=:minRating)
                     AND (weight IS NULL OR weight>=:minVotes))) AS allowed
                FROM scoped""", params)
            self.counts = dict(db.execute("""SELECT
                count(*) FILTER(WHERE NOT excluded AND owned) AS ownedCount,
                count(*) FILTER(WHERE NOT excluded AND NOT owned AND allowed) AS missingCount,
                count(DISTINCT id) FILTER(WHERE excluded AND allowed) AS exclusionCount,
                count(*) FILTER(WHERE active AND NOT allowed) AS ratingHiddenCount,
                count(*) FILTER(WHERE active AND allowed) AS resultEntryCount FROM matches""").fetchone())
            db.execute("""CREATE TABLE groupset AS SELECT grp,sortkey(grp) AS groupKey,
                min(pos) FILTER(WHERE active) AS firstPos,
                count(*) FILTER(WHERE active AND allowed) AS total,
                count(*) FILTER(WHERE NOT excluded AND NOT owned AND allowed) AS missing,
                max(active AND allowed AND NOT owned AND NOT excluded) AS eligible
                FROM matches GROUP BY grp HAVING total>0""")
            db.execute('CREATE UNIQUE INDEX by_group ON groupset(grp)')
            if seed:
                self.origins = None
                db.execute('DROP TABLE IF EXISTS origins')
                db.execute('CREATE TABLE origins AS SELECT grp,firstPos FROM groupset')
                db.execute('CREATE UNIQUE INDEX origin_group ON origins(grp)')
            if preserve:
                db.execute("""UPDATE groupset SET firstPos=(
                           SELECT firstPos FROM origins WHERE origins.grp=groupset.grp)""")
            self.order(q)
            db.execute('DROP TABLE matches')
        if preserve or seed:
            self.origins = scope
        self.rules = rules
        self.selection = key

    def order(self, q):
        sort = q['sort']
        desc = q.get('direction') == 'desc' or (
            not q.get('direction') and sort not in ('name', 'default'))
        direction = 'DESC' if desc else 'ASC'
        column = {'name': 'sortkey(title)', 'year': 'yr', 'votes': 'weight', 'rating': 'score'}.get(sort)
        if column:
            order = f'{column} {direction} NULLS LAST, x.pos'
            if q['display'] == 'cards':
                order = 'min(rank) OVER(PARTITION BY grp), rank'
        elif sort == 'missingCount':
            order = f'missing {direction}, groupKey, firstPos, x.pos'
        elif q['display'] == 'cards':
            order = 'firstPos, x.pos'
        else:
            order = f'groupKey {direction}, firstPos, x.pos'
        rank = (f'row_number() OVER(ORDER BY {column} {direction} NULLS LAST,x.pos)'
                if column and q['display'] == 'cards' else '0')
        # A series label can be a long translated recommendation source.
        # Store its group row number once per hit and resolve it only on read.
        target = 'positions' if self.series else 'ordered'
        ref = 'groupset.rowid AS gid' if self.series else 'grp'
        if not column:
            self.db.execute(f"""CREATE TABLE {target} AS SELECT x.pos,{ref} FROM matches x
                             JOIN groupset USING(grp) WHERE active AND allowed ORDER BY {order}""")
        else:
            self.db.execute(f"""CREATE TABLE {target} AS WITH ranked AS (
                SELECT x.pos,x.grp,x.score,x.weight,title,yr,{rank} AS rank
                FROM matches x JOIN movies USING(pos) WHERE active AND allowed)
                SELECT x.pos,{ref} FROM ranked x JOIN groupset USING(grp) ORDER BY {order}""")
        if self.series:
            self.db.execute("""CREATE VIEW ordered AS SELECT p.rowid AS rowid,p.pos,g.grp
                             FROM positions p JOIN groupset g ON g.rowid=p.gid""")

    def page(self, q, source):
        size = 50 if q['display'] == 'table' else 60
        page = min(q['page'], max(1, (self.counts['resultEntryCount'] + size - 1) // size))
        groups = []
        window = self.db.execute("""SELECT m.*,grp,total,missing,eligible FROM ordered o
                JOIN movies m USING(pos) JOIN groupset USING(grp)
                WHERE o.rowid>? ORDER BY o.rowid LIMIT ?""", ((page - 1) * size, size)).fetchall()
        originals = {}
        if self.direct:
            if not isinstance(source, movie_store.Rows):
                raise Expired
            originals = source.page_by_position([r['pos'] for r in window
                                                 if not r['orphan'] and r['payload'] is None])
        for r in window:
            if not groups or groups[-1]['name'] != r['grp']:
                groups.append(dict(name=r['grp'], total=r['total'], missing=r['missing'],
                                   eligible=bool(r['eligible']), gaps=[]))
            if r['orphan']:
                item = {self.id_field: r['id'], 'name': r['title'], 'year': '', 'orphan': True}
            else:
                item = originals[r['pos']] if r['payload'] is None else json.loads(r['payload'])
            if not self.series:
                item['collectionName'] = r['grp']
            if q['imdb'] and r['imdbId']:
                item.update(imdbId=r['imdbId'], imdbRating=r['imdbRating'], imdbVotes=r['imdbVotes'])
            groups[-1]['gaps'].append(item)
        result = dict(self.counts, page=page, groups=groups, genres=self.genres, libraries=self.libraries)
        if self.series and q.get('options'):
            prefix = q.get('seriesPrefix', '') if self.series == 'tmdb' else ''
            result['seriesGroups'] = [r[0] for r in self.db.execute(
                'SELECT DISTINCT coalesce(?||collection,?) FROM movies WHERE NOT orphan',
                (prefix, q['unknown']))]
            result['seriesYears'] = self.years
        return result

    def action(self, app, q, ignored, signature):
        condition = 'grp=?' if 'group' in q else 'id=?'
        self.db.execute('DROP TABLE IF EXISTS targets')
        self.db.execute(f"""CREATE TABLE targets AS SELECT DISTINCT id FROM ordered JOIN movies USING(pos)
                        WHERE {condition} AND (? OR NOT owned)""", (q.get('group', q.get('id')), q['excluded']))
        self.db.execute('CREATE UNIQUE INDEX target_id ON targets(id)')
        count = self.db.execute('SELECT count(*) FROM targets').fetchone()[0]
        if not count:
            raise Expired
        if q['action'] == 'preview':
            shared = self.db.execute("""WITH names AS (
                SELECT DISTINCT m.id,j.value FROM movies m JOIN targets USING(id),json_each(m.libs) j)
                SELECT DISTINCT value FROM names WHERE id IN
                (SELECT id FROM names GROUP BY id HAVING count(*)>1) ORDER BY value""")
            return dict(signature=signature, count=count, shared=[r[0] for r in shared])
        with _rules:
            self.check(app)
            if signature != q.get('signature') or ignored != config_store.get(self.rule_key, []):
                raise Expired
            if q['excluded']:
                ids = {r[0] for r in self.db.execute('SELECT id FROM targets')}
                updated = [i for i in ignored if i not in ids]
            else:
                updated = ignored + [r[0] for r in self.db.execute('SELECT id FROM targets')]
            config_store.put(self.rule_key, updated)
        return dict(count=count)

    def export(self, extension):
        columns = ['Group', 'Title', 'Year', 'ID', 'Owned']
        cursor = self.db.execute("""SELECT grp,title,yearText,id,owned FROM ordered o
                                  JOIN movies USING(pos) ORDER BY o.rowid""")
        rows = ((grp, title, year or '', tid,
                 'Yes' if owned else 'No') for grp, title, year, tid, owned in cursor)
        return history_export.export_file(columns, rows, extension, 'Gaps')
