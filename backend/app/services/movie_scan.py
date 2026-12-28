"""Per-run collection resolution. No transaction spans a provider call."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from app.services import movie_store
from app.services.redaction import redact_sensitive_text
from app.services.scan_progress import gap_scan_warning


def incremental_keys(prior, movies, key):
    keys = movie_store.IdSet(prior['owned_keys'])
    current = movie_store.IdSet(key(movie) for movie in movies)
    return keys if all(value in current for value in keys) else None


def find(service, api_key, movies, owned, show_existing, generation, prior, workers):
    from app.services.tmdb_service import TmdbGapScanResult, TmdbMovieLookupError

    denied = threading.Event()

    def active():
        return not denied.is_set() and service._scan.is_current(generation)

    def lookup(movie):
        if not active():
            return None
        mid = movie.get('tmdbId')
        try:
            mid = service.resolve_tmdb_id(api_key, mid, movie.get('imdbId'), movie.get('name'), movie.get('year'))
            if mid and movie.get('tmdbId') and hasattr(service, '_movie_db'):
                group = service._get_collection_id(api_key, mid, checked=True)
            else:
                group = service._get_collection_id(api_key, mid) if mid else None
            return mid, group, None
        except TmdbMovieLookupError as error:
            if error.status in (401, 403):
                denied.set()
            return mid, None, str(error)

    def lookup_batch(batch):
        return [(i, lookup(movie)) for i, movie in batch]

    def fetch(group):
        if not active():
            return None
        try:
            if hasattr(service, '_movie_db'):
                return service._get_collection(api_key, group, checked=True)
            return service._get_collection(api_key, group)
        except TmdbMovieLookupError as error:
            if error.status in (401, 403):
                denied.set()
            return str(error)

    def label(movie, mid):
        name = f'"{movie.get("name") or "Unknown title"}"'
        if movie.get('year'):
            name += f' ({movie["year"]})'
        if mid:
            name += f', TMDB {mid}'
        if movie.get('libraries'):
            name += f' in {", ".join(movie["libraries"])}'
        return name

    with closing(movie_store.workspace()) as db:
        db.executescript("""
            CREATE TABLE resolved (pos INTEGER PRIMARY KEY, mid INTEGER, group_id INTEGER,
                                   libraries TEXT, label TEXT, error TEXT);
            CREATE INDEX by_group ON resolved(group_id, pos);
            CREATE INDEX failed_ids ON resolved(mid) WHERE error IS NOT NULL;
            CREATE TABLE groups_found (id INTEGER PRIMARY KEY, name TEXT, error TEXT);
            CREATE TABLE parts (group_id INTEGER, pos INTEGER, data TEXT, PRIMARY KEY(group_id,pos));
            CREATE TABLE previous (name TEXT, library TEXT, PRIMARY KEY(name,library));
            CREATE TABLE output (name TEXT, year TEXT, mid INTEGER, payload TEXT);
        """)
        fallback = movie_store.IdSet()
        keys = prior['_keys'] if prior else None
        encode = json.JSONEncoder(separators=(',', ':')).encode
        processed = 0
        fallback_titles = None
        unknown = False

        def resolve(pool, additions):
            nonlocal processed
            selected = ((i, m) for i, m in enumerate(movies)
                        if keys is None or (service._movie_key(m) not in keys) == additions)
            for batch in movie_store.batches(selected, 256):
                if not active():
                    break
                direct = [m.get('tmdbId') for _, m in batch if m.get('tmdbId')]
                cached = service._memberships(direct)
                pending = [(i, m) for i, m in batch if m.get('tmdbId') not in cached]
                # Amortize future scheduling on large misses while keeping all
                # workers available and checking cancellation before every call.
                size = max(1, len(pending) // (workers * 2))
                chunks = movie_store.batches(pending, size)
                results = dict(pair for chunk in pool.map(lookup_batch, chunks) for pair in chunk)
                rows, ids, titles = [], [], []
                for i, movie in batch:
                    mid = movie.get('tmdbId')
                    outcome = (mid, cached[mid], None) if mid in cached else results.get(i)
                    if outcome is None:
                        continue
                    mid, group, error = outcome
                    if mid:
                        ids.append(mid)
                    elif movie.get('name'):
                        titles.append(_title_key(movie))
                    rows.append((i, mid, group, encode(movie.get('libraries') or []), label(movie, mid), error))
                owned.update(ids)
                fallback.update(titles)
                with db:
                    db.executemany('INSERT INTO resolved VALUES (?,?,?,?,?,?)', rows)
                processed += len(rows)
                service._scan.update(generation, processed=processed, current_movie=batch[-1][1].get('name', ''))
            total = db.execute('SELECT count(DISTINCT group_id) FROM resolved').fetchone()[0]
            service._scan.update(generation, collections_found=total)

        def save(rows):
            db.executemany('INSERT INTO output VALUES (?,?,?,?)', (
                (g['collectionName'], g['year'], g['tmdbId'], encode(g))
                for g in rows if not unknown or g['owned']
            ))

        def render(group, name, parts, failures):
            libraries = {lib for libs, in db.execute(
                'SELECT DISTINCT libraries FROM resolved WHERE group_id=?', (group,))
                for lib in json.loads(libs)}
            if prior:
                libraries.update(lib for lib, in db.execute('SELECT library FROM previous WHERE name=?', (name,)))
            if failures:
                for part in parts():
                    if not active():
                        return
                    for libs, in db.execute('SELECT libraries FROM resolved WHERE mid=? AND error IS NOT NULL',
                                            (part['id'],)):
                        libraries.update(json.loads(libs))
            for page in movie_store.batches(parts()):
                if not active():
                    return
                page_ids = (owned.matching(part['id'] for part in page)
                            if isinstance(owned, movie_store.IdSet) else owned)
                data = dict(name=name, parts=page)
                save(service._build_gap_entries(data, page_ids, show_existing, fallback_titles, libraries))

        def collections(pool):
            nonlocal fallback_titles, unknown
            fallback_titles = fallback if fallback else None
            failures, unknown = db.execute("""
                SELECT count(*), coalesce(max(mid IS NULL OR mid=0),0)
                FROM resolved WHERE error IS NOT NULL
            """).fetchone()
            # Keyset paging keeps the read cursor closed during network I/O.
            last = 0
            while active():
                page = db.execute("""
                    SELECT DISTINCT group_id FROM resolved WHERE group_id>?
                    AND group_id NOT IN (SELECT id FROM groups_found) ORDER BY group_id LIMIT ?
                """, (last, workers)).fetchall()
                if not page:
                    break
                ids = [row[0] for row in page]
                last = ids[-1]
                cached = service._scan_collections(ids)
                misses = pool.map(fetch, (group for group in ids if group not in cached))
                for group in ids:
                    if not service._scan.is_current(generation):
                        return
                    result = cached.pop(group) if group in cached else next(misses)
                    if result is None:
                        continue
                    if isinstance(result, str):
                        with db:
                            db.execute('INSERT INTO groups_found VALUES (?,NULL,?)', (group, result))
                        continue
                    with db:
                        name = result.get('name', 'Unknown Collection')
                        db.execute('INSERT INTO groups_found VALUES (?,?,NULL)', (group, name))
                        if keys is None:
                            render(group, name, lambda: result['parts'], failures)
                        else:
                            db.executemany('INSERT INTO parts VALUES (?,?,?)',
                                           ((group, i, json.dumps(p)) for i, p in enumerate(result['parts'])))

        if keys is not None:
            owned.update(m['tmdbId'] for m in movies if m.get('tmdbId'))
            total = sum(service._movie_key(m) not in keys for m in movies)
        else:
            total = len(movies)
        service._scan.update(generation, total=total)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            resolve(pool, True)
            collections(pool)
            if prior and active() and (db.execute('SELECT 1 FROM resolved WHERE error IS NOT NULL').fetchone()
                                       or db.execute('SELECT 1 FROM groups_found WHERE error IS NOT NULL').fetchone()):
                prior = None
                service._scan.update(generation, total=len(movies))
                resolve(pool, False)
                collections(pool)

        if not service._scan.is_current(generation):
            return TmdbGapScanResult()
        service._save_collection_cache()
        unchecked, unknown = db.execute("""
            SELECT count(*), coalesce(max(r.mid IS NULL OR r.mid=0),0)
            FROM resolved r LEFT JOIN groups_found g ON g.id=r.group_id
            WHERE r.error IS NOT NULL OR g.error IS NOT NULL
        """).fetchone()
        problems = [f'{name}: {error}' for name, error in db.execute(
            'SELECT label,error FROM resolved WHERE error IS NOT NULL ORDER BY pos LIMIT 5')]
        for group, name, error in db.execute("""
            SELECT g.id, (SELECT label FROM resolved WHERE group_id=g.id ORDER BY pos LIMIT 1), g.error
            FROM groups_found g WHERE g.error IS NOT NULL ORDER BY g.id LIMIT ?
        """, (5-len(problems),)):
            problems.append(f'Collection {group} for {name}: {error}')
        if denied.is_set() or (unchecked and unchecked == len(movies)):
            message = ('TMDB denied the movie scan. Check the TMDB API key and permissions.' if denied.is_set()
                       else 'TMDB could not verify any movies.')
            return TmdbGapScanResult(error=redact_sensitive_text(f'{message} {"; ".join(problems)}'))

        with db:
            if prior:
                db.execute('CREATE INDEX group_name ON groups_found(name)')
                db.executemany('INSERT OR IGNORE INTO previous VALUES (?,?)', (
                    (g['collectionName'], lib) for g in prior['gaps'] for lib in g.get('libraries') or ()
                ))
                fallback.update(_title_key(m) for m in movies if m.get('name') and not m.get('tmdbId')
                                and service._movie_key(m) in keys)

            if keys is not None:
                # An incremental lookup may need to retry the unchanged seeds.
                # Only this path needs a replayable copy of all fetched groups.
                fallback_titles = fallback if fallback else None
                for group, name in db.execute('SELECT id,name FROM groups_found WHERE error IS NULL ORDER BY id'):
                    if not active():
                        return TmdbGapScanResult()

                    def stored_parts():
                        rows = db.execute('SELECT data FROM parts WHERE group_id=? ORDER BY pos', (group,))
                        return (json.loads(p) for p, in rows)

                    render(group, name, stored_parts, unchecked)
            if prior:
                save(g for g in prior['gaps'] if not db.execute(
                    'SELECT 1 FROM groups_found WHERE name=?', (g['collectionName'],)).fetchone())

        # Sort keys and row ids only. SQLite would otherwise spool all the
        # descriptions and poster URLs a second time in its temporary sorter.
        db.execute('CREATE INDEX output_order ON output(name, year, mid)')
        gaps = movie_store.Rows.from_encoded(db.execute(
            'SELECT payload FROM output ORDER BY name,year,mid,rowid'))
        checked = len(movies) - unchecked
        failure_count = sum(db.execute(f'SELECT count(*) FROM {table} WHERE error IS NOT NULL').fetchone()[0]
                            for table in ('resolved', 'groups_found'))
        warning = gap_scan_warning('movies', checked, unchecked, gaps, problems, problem_count=failure_count)
        if unknown:
            warning += ' Missing results are unavailable until TMDB can identify the affected owned movies.'
        return TmdbGapScanResult(gaps=gaps, warning=warning, checked_count=checked, unchecked_count=unchecked)


def _title_key(movie):
    return f'{movie["name"].strip().lower()}|{str(movie.get("year") or "")[:4]}'
