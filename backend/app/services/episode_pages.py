"""Temporary indexes for one published episode scan and its server-wide rules."""
import hashlib
import json
import re
import sqlite3
import threading
import weakref
from collections import OrderedDict
from contextlib import closing, nullcontext

from app.services import history_export, movie_store, orphans
from app.services.audio_pages import sort_key
from app.services.storage_errors import use_projection


class Expired(Exception):
    pass


def version(scope, result, rules):
    result = result or {}
    rows = result.get('shows', [])
    stamp = (scope, result.get('completedAt'), str(getattr(rows, 'path', None)),
             len(rows), result.get('libraries'), rules.fingerprint)
    return hashlib.sha256(json.dumps(stamp).encode()).hexdigest()


def number(value, minimum=0):
    if not isinstance(value, str) or not re.fullmatch('[0-9]{1,12}', value) or int(value) < minimum:
        raise ValueError('Invalid episode position')
    return int(value)


def natural(text):
    return re.sub(r'[0-9]+', lambda m: m[0].lstrip('0').zfill(20), sort_key(text))


def grouped_exclusions(details):
    groups = {}
    for entry in details:
        key = entry['tmdbId']
        if key not in groups:
            groups[key] = dict(tmdbId=key, name=entry.get('name') or f'TMDB #{key}',
                               library=entry.get('library') or '', posterUrl=entry.get('posterUrl'),
                               year=entry.get('year'), seasons={}, missingEpisodeCount=0,
                               exclusion=dict(wholeShow=False, episodeCount=0))
        show = groups[key]
        season, episode = entry['season'], entry['episode']
        if season is None:
            show['exclusion']['wholeShow'] = True
            continue
        row = show['seasons'].setdefault(season, dict(number=season, episodes=[], missingCount=0,
                                                     wholeSeason=False))
        if episode is None:
            row['wholeSeason'] = True
        else:
            row['episodes'].append(dict(number=episode, name=entry.get('episodeName') or '',
                                        airDate=entry.get('airDate') or ''))
            show['exclusion']['episodeCount'] += 1
    for show in groups.values():
        show['seasons'] = [show['seasons'][i] for i in sorted(show['seasons'])]
        show['affectedSeasonCount'] = len(show['seasons'])
        for season in show['seasons']:
            season['episodes'].sort(key=lambda ep: ep['number'])
        yield show


class Pages:
    def __init__(self):
        self.lock = threading.Lock()
        self.indexes = OrderedDict()

    def read(self, service, scope, args):
        status, result, rules = service.snapshot(scope)
        token = version(scope, result, rules)
        if args.get('snapshotId', token) != token:
            raise Expired
        with self.lock:
            index = self.indexes.get(scope)
            if not index or index.token != token:
                index = self.indexes[scope] = Index(token)
            self.indexes.move_to_end(scope)
            if len(self.indexes) > 4:
                self.indexes.popitem(last=False)
        # No publication lock during projection, paging or file creation.
        with use_projection(index):
            if index.db is None:
                index.absent = orphans.marks('episodes/' + scope) if rules else {}
                index.build(result, rules)
            response = index.query(args, status, result, rules)
        _, latest, current = service.snapshot(scope)
        if version(scope, latest, current) != token:
            if hasattr(response, 'close'):
                response.close()
            raise Expired
        return response


class Index:
    def __init__(self, token):
        self.token = token
        self.lock = threading.Lock()
        self.db = None

    def build(self, result, rules):
        from app.services.tv_completeness import _visible

        db = movie_store.workspace()
        db.row_factory = sqlite3.Row
        db.create_function('natural_key', 1, natural)
        db.create_function('name_key', 1, sort_key)
        db.execute("""CREATE TABLE shows(pos INTEGER PRIMARY KEY, excluded, id, name, folded, year,
                   library, sources, missing, owned, affected, specialMissing, specialOwned,
                   specialAffected, whole, meta, payload)""")
        self.libraries = set()
        self.years = [set(), set()]
        self.owned = bool(result and result.get('includesOwnedEpisodes'))
        self.absent_shows = {key.split('/')[0]: stamp for key, stamp in getattr(self, 'absent', {}).items()}
        scanned = (result or {}).get('libraries', [])

        def records(work):
            if rules:
                work.execute('CREATE TABLE originals(id, pos INTEGER PRIMARY KEY)')
            for pos, original in enumerate((result or {}).get('shows', []), 1):
                if rules:
                    work.execute('INSERT INTO originals VALUES(?,?)', (original['tmdbId'], pos))
                show = next(_visible([original], rules), None) if rules else original
                if show:
                    yield pos, show, False
            if rules:
                for pos, show in enumerate(self.exclusions(work, result, rules), 1):
                    yield -pos, show, True

        # Release grouping tables and their page cache immediately after the build.
        scratch = closing(movie_store.workspace()) if rules else nullcontext()
        with db, scratch as work:
            for pos, show, excluded in records(work):
                seasons = show['seasons']
                library = show['library']
                sources = []
                if excluded and library:
                    sources = [library] if library in scanned else library.split(', ')
                    self.libraries.update(sources)
                if show.get('year') is not None:
                    self.years[excluded].add(show['year'])
                missing = show['exclusion']['episodeCount'] if excluded else show['missingEpisodeCount']
                owned = 0 if excluded else sum(len(s['episodes']) - s['missingCount'] for s in seasons)
                special = next((s for s in seasons if s['number'] == 0), None)
                sm = so = sa = 0
                if special:
                    sm = len(special['episodes']) if excluded else special['missingCount']
                    so = len(special['episodes']) - sm
                    sa = int(excluded or sm > 0)
                meta = {k: v for k, v in show.items() if k != 'seasons'}
                if excluded:
                    stamp = self.absent_shows.get(str(show['tmdbId']))
                    if stamp:
                        meta['orphanedAt'] = stamp
                db.execute('INSERT INTO shows VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                    pos, excluded, show['tmdbId'], show['name'], show['name'].lower(), show.get('year'),
                    library, json.dumps(sources), missing, owned, show['affectedSeasonCount'], sm, so, sa,
                    excluded and show['exclusion']['wholeShow'], json.dumps(meta),
                    json.dumps(seasons) if excluded else None))
            db.execute('CREATE INDEX by_show ON shows(id,excluded)')
        self.years = [sorted(years, reverse=True) for years in self.years]
        self.libraries = sorted(self.libraries)
        self.incomplete = db.execute('SELECT count(DISTINCT id) FROM shows WHERE NOT excluded').fetchone()[0]
        self.db = db
        weakref.finalize(self, db.close)

    @staticmethod
    def exclusions(db, result, rules):
        from app.services.tv_completeness import _exclusion_details

        # A show may occur in multiple libraries or no longer be present.
        # Group by first rule position, keeping each show's rules together.
        db.execute('CREATE INDEX original_show ON originals(id)')
        db.execute('CREATE TABLE rule_keys(id, key)')
        db.executemany('INSERT INTO rule_keys VALUES(?,?)',
                       ((rule['tmdbId'], key) for key, rule in rules.items()))
        db.execute('CREATE INDEX rule_show ON rule_keys(id)')
        ids = db.execute('SELECT id FROM rule_keys GROUP BY id ORDER BY min(rowid)')
        source = (result or {}).get('shows', [])
        for batch in movie_store.batches(ids, 64):
            keys = [r[0] for r in batch]
            marks = ','.join('?' for _ in keys)
            entries = [rules[r[0]] for r in db.execute(
                f'SELECT key FROM rule_keys WHERE id IN ({marks}) ORDER BY rowid', keys)]
            positions = db.execute(
                f'SELECT pos FROM originals WHERE id IN ({marks}) ORDER BY pos', keys)
            def originals():
                for rows in movie_store.batches(positions, 16):
                    ordered = [r[0] for r in rows]
                    items = Index.originals(source, ordered)
                    for pos in ordered:
                        yield items[pos]

            yield from grouped_exclusions(_exclusion_details({'shows': originals()}, entries))

    def selection(self, args, excluded):
        prefix = 'ex' if excluded else ''
        library = args.get(prefix + 'library', '')
        year = args.get(prefix + 'year', '')
        specials = args.get(prefix + 'specials') == 'true'
        if year and year not in map(str, self.years[excluded]):
            year = ''
        if excluded and library not in self.libraries:
            library = ''
        params = dict(excluded=excluded, hide=int(not specials), year=year, library=library,
                      search=args.get(prefix + 'search', '').strip().lower())
        orphan_filter = ("AND json_extract(meta,'$.orphanedAt') IS NOT NULL"
                         if excluded and args.get('orphans') == 'true' else '')
        sql = f"""WITH selected AS (
                SELECT *, missing-:hide*specialMissing AS gaps, owned-:hide*specialOwned AS have,
                       affected-:hide*specialAffected AS seasons
                FROM shows WHERE excluded=:excluded {orphan_filter} AND instr(folded,:search)
                AND (:year='' OR CAST(year AS TEXT)=:year)
                AND (:library='' OR (NOT excluded AND library=:library)
                    OR (excluded AND :library IN (SELECT value FROM json_each(sources))))
                AND (CASE WHEN excluded THEN whole OR seasons>0 ELSE gaps>0 END)
                ) """
        return sql, params

    def query(self, args, status, result, rules):
        excluded = args.get('excluded') == 'true'
        view = args.get('view', 'missing')
        mode = args.get('display', 'table')
        if view not in ('all', 'owned', 'missing') or mode not in ('cards', 'table'):
            raise ValueError
        if not self.owned or excluded:
            view = 'all'
        if args.get('issues') == 'true':
            return dict(details=list((result or {}).get('uncheckedDetails', [])))
        if 'details' in args:
            values = args['details'].split(',')
            if len(values) > 10 or 'detail' in args or 'season' in args:
                raise ValueError
            positions = [number(value, 1) * (-1 if excluded else 1) for value in values]
            if len(set(positions)) != len(positions):
                raise ValueError
            marks = ','.join('?' for _ in positions)
            batch = self.db.execute(f'SELECT pos FROM shows WHERE pos IN ({marks})', positions).fetchall()
            if len(batch) != len(positions):
                raise Expired
            hide = args.get('exspecials' if excluded else 'specials') != 'true'
            return dict(details={
                str(abs(pos)): [dict(s, episodes=[], total=len(s['episodes']), visible=len(episodes))
                                for s, episodes in self.filtered(seasons, excluded, hide, view)]
                for pos, seasons in self.seasons(batch, result, rules).items()
            })
        if args.get('detail'):
            pos = number(args['detail'], 1) * (-1 if excluded else 1)
            row = self.db.execute('SELECT pos FROM shows WHERE pos=?', (pos,)).fetchone()
            if not row:
                raise Expired
            hide = args.get('exspecials' if excluded else 'specials') != 'true'
            seasons = self.seasons([row], result, rules)[pos]
            summaries = []
            target = number(args['season']) if 'season' in args else None
            for season, episodes in self.filtered(seasons, excluded, hide, view):
                if target == season['number']:
                    return dict(episodes=episodes)
                summaries.append(dict(season, episodes=[], total=len(season['episodes']), visible=len(episodes)))
            if target is not None:
                raise Expired
            return dict(seasons=summaries)

        sql, params = self.selection(args, False)
        counts = dict(self.db.execute(sql + """SELECT total(gaps) AS missing,total(have) AS owned
                                 FROM selected""", params).fetchone())
        counts = {k: int(v) for k, v in counts.items()}
        counts['all'] = counts['missing'] + counts['owned']
        if excluded:
            sql, params = self.selection(args, True)
        direction = 'DESC' if args.get('descending') == 'true' else 'ASC'
        order = {'name': 'natural_key(name)', 'library': 'natural_key(library)',
                 'seasons': 'seasons', 'episodes': 'gaps', 'year': 'year'}
        sort = args.get('sort', 'default')
        if sort == 'default':
            by = 'name_key(name), -pos' if excluded else 'pos'
        elif sort in order:
            tie = 'CASE WHEN year IS NOT NULL THEN name_key(name) END' if sort == 'year' else 'name_key(name)'
            by = f'{order[sort]} {direction} NULLS LAST, {tie}, abs(pos)'
        else:
            raise ValueError
        where = ' FROM selected' + (' WHERE have>0' if view == 'owned' else '')
        query = sql + 'SELECT pos,meta,gaps,seasons,sources' + where + ' ORDER BY ' + by
        if 'format' in args:
            if args['format'] not in ('csv', 'xlsx'):
                raise ValueError
            return self.export(lambda: self.db.execute(query, params), result, rules, excluded,
                               params['hide'], view, args['format'])
        total = self.db.execute(sql + 'SELECT count(*)' + where, params).fetchone()[0]
        size = 60 if mode == 'cards' else 50
        page = min(number(args.get('page', '1'), 1), max(1, (total + size - 1) // size))
        shows = []
        for row in self.db.execute(query + ' LIMIT :size OFFSET :offset',
                                   dict(params, size=size, offset=(page - 1) * size)):
            show = json.loads(row['meta'])
            if excluded:
                show['exclusion']['episodeCount'] = row['gaps']
                shared = json.loads(row['sources'])
            else:
                show['missingEpisodeCount'] = row['gaps']
                shared = [r[0] for r in self.db.execute(
                    "SELECT DISTINCT library FROM shows WHERE id=? AND NOT excluded AND library<>''",
                    (show['tmdbId'],))]
            show.update(affectedSeasonCount=row['seasons'], position=abs(row['pos']), shared=shared, seasons=[])
            shows.append(show)
        if args.get('inline') == 'true':
            remaining = 512 * 1024
            for batch in movie_store.batches(shows, 4):
                if remaining <= 0:
                    break
                positions = [dict(pos=s['position'] * (-1 if excluded else 1)) for s in batch]
                source = self.seasons(positions, result, rules)
                for show, entry in zip(batch, positions):
                    details = [dict(s, episodes=episodes, total=len(s['episodes']), visible=len(episodes))
                               for s, episodes in self.filtered(source[entry['pos']], excluded, params['hide'], view)]
                    remaining -= len(json.dumps(details))
                    if remaining < 0:
                        break
                    show['seasons'] = details
        window = dict(snapshotId=self.token, counts=counts, total=total, page=page, shows=shows,
                      years=self.years[0], excludedYears=self.years[1], exclusionLibraries=self.libraries,
                      exclusionCount=len(rules), issueCount=len((result or {}).get('uncheckedDetails', [])))
        summary = None
        if result:
            summary = dict(result, shows=[], uncheckedDetails=[], incompleteCount=self.incomplete)
        return dict(status, result=summary, exclusions=[], window=window)

    @staticmethod
    def originals(source, positions):
        if isinstance(source, movie_store.Rows):
            return source.page_by_position(positions)
        return {p: source[p - 1] for p in positions}

    def seasons(self, batch, result, rules):
        from app.services.tv_completeness import _visible

        positions = [r['pos'] for r in batch]
        if positions[0] < 0:
            marks = ','.join('?' for _ in positions)
            return {pos: json.loads(payload) for pos, payload in self.db.execute(
                f'SELECT pos,payload FROM shows WHERE pos IN ({marks})', positions)}
        rows = self.originals(result['shows'], positions)
        return {p: (next(_visible([row], rules)) if rules else row)['seasons']
                for p, row in rows.items()}

    @staticmethod
    def filtered(seasons, excluded, hide, view):
        for season in seasons:
            if hide and season['number'] == 0:
                continue
            episodes = season['episodes']
            if view != 'all':
                episodes = [e for e in episodes if bool(e.get('owned')) == (view == 'owned')]
            if excluded or episodes:
                yield season, episodes

    def export(self, select, result, rules, excluded, hide, view, extension):
        def records():
            for batch in movie_store.batches(select(), 16):
                seasons = self.seasons(batch, result, rules)
                for row in batch:
                    show = json.loads(row['meta'])
                    base = dict(Show=show['name'], Year=show.get('year') or '',
                                Library=show['library'], TMDB=show['tmdbId'])
                    if excluded and show['exclusion']['wholeShow']:
                        yield dict(base, Scope='Show', Status='Excluded')
                    for season, episodes in self.filtered(seasons[row['pos']], excluded, hide, view):
                        parent = dict(base, Season=season['number'])
                        if excluded and season['wholeSeason']:
                            yield dict(parent, Scope='Season', Status='Excluded')
                        for episode in episodes:
                            code = f"S{season['number']:02}E{episode['number']:02}"
                            yield dict(parent, Scope='Episode', Episode=code, Title=episode['name'],
                                       AirDate=episode['airDate'], Status='Excluded' if excluded else
                                       'Owned' if episode.get('owned') else 'Missing')

        # SheetJS adds keys in first-occurrence order for mixed rule scopes.
        columns = {}
        for record in records():
            columns.update(record)
            if 'Episode' in columns:
                break
        rows = ([record.get(key) for key in columns] for record in records())
        return history_export.export_file(columns, rows, extension, 'Episodes')
