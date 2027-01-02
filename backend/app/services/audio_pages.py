"""Disk-backed projections of immutable movie scans, private to this process."""
import hashlib
import json
import sqlite3
import threading
import unicodedata
from collections import OrderedDict
from functools import lru_cache
from itertools import islice

from app.services import audio_store, orphans, exclusion_store
from app.services.audio_analysis import AudioAnalysisError


def generation(profile):
    identity = [profile['scope'], profile['id'], profile['snapshot'], profile['exclusions']]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def inline_episodes(season, rows, compact):
    """Share repeated audio data within one bounded season, preserving optional fields."""
    if compact and len(rows) >= 4:
        templates, episodes = [], []
        individual = ('id', 'episode', 'title', 'year', 'webUrl', 'posterUrl', 'rules')
        for row in rows:
            common = row.copy()
            fields = {k: common.pop(k) for k in individual if k in common}
            try:
                index = templates.index(common)
            except ValueError:
                # Limit comparisons and fall back for heterogeneous seasons.
                if len(templates) >= min(8, len(rows) // 2):
                    break
                index = len(templates)
                templates.append(common)
            episodes.append([index, fields])
        else:
            season['compact'] = dict(templates=templates, episodes=episodes)
            return
    season['rows'] = rows


def validate(query):
    if not isinstance(query, dict):
        raise AudioAnalysisError('Invalid page.', 'filters')
    f = query.get('filters')
    if (not isinstance(f, dict)
            or not all(isinstance(f.get(k), str) for k in ('query', 'available', 'missing', 'library'))
            or not all(type(f.get(k)) is bool for k in ('missingPreferred', 'monolingual',
                       'multilingualWithoutPreferred', 'unknown', 'inconsistent'))
            or (type(f.get('grouped')) is not bool and f.get('grouped') != 'standalone')
            or f.get('view') not in ('matching', 'all', 'issues', 'compliant', 'undetermined')
            or (f.get('languageCount') is not None and type(f['languageCount']) not in (int, float))
            or query.get('sort') not in ('title', 'library', 'issues', 'year')
            or query.get('direction') not in ('asc', 'desc')
            or type(query.get('excluded')) is not bool
            or query.get('display') not in ('table', 'cards')
            or type(query.get('page')) is not int or not 1 <= query['page'] <= 10**9
            or type(query.get('offset', 0)) is not int or not 0 <= query.get('offset', 0) <= 10**9
            or not isinstance(query.get('group', ''), str)
            or ('season' in query and ('group' not in query or
                    (query['season'] is not None and type(query['season']) is not int)))
            or type(query.get('complete', False)) is not bool
            or query.get('format') not in (None, 'csv', 'xlsx')):
        raise AudioAnalysisError('Invalid filters.', 'filters')


# Common French and English punctuation in localeCompare order. Keep the
# prefix below '0' and the weights free of digits for natural episode sorting.
_PUNCTUATION = " _-‐‑–—,;:!¡?¿.·'‘’\"“”«»()[]{}@*/\\&#%•′″`^+<=>|~$"
_PRIMARY = {ord(c): '\x01' + chr(65 + i) for i, c in enumerate(_PUNCTUATION)}
_PRIMARY[ord('\xa0')] = _PRIMARY[ord(' ')]
_ACCENTS = {c: chr(i) for i, c in enumerate(
    '\u0301\u0300\u0306\u0302\u030c\u030a\u0308\u030b\u0303\u0307\u0338\u0327\u0328\u0304', 2)}
_LIGATURES = {'œ': 'oe', 'æ': 'ae'}


def sort_key(text):
    # Compare base letters first, then accents and finally case. A ligature
    # sorts with its expansion but after the ordinary spelling on a tie.
    if not text.isascii():
        # A BOM has no sorting weight. Keep the original value for display
        # and CSV formula detection, which must inspect the full prefix.
        text = unicodedata.normalize('NFC', text).replace('…', '...').replace('\ufeff', '')
    case = ''.join('1' if c.isupper() else '0' for c in text)
    if text.isascii():
        return '\0'.join((text.lower().translate(_PRIMARY), '\x01' * len(text), case))
    letters, accents = [], []
    for c in unicodedata.normalize('NFD', text.casefold()):
        if unicodedata.combining(c):
            accents.append(_ACCENTS.get(c, c))
        elif c in _LIGATURES:
            letters.append(_LIGATURES[c])
            accents.append('\x01\xff\x01')
        else:
            letters.append(c)
            accents.append('\x01')
    return '\0'.join((''.join(letters).translate(_PRIMARY), ''.join(accents), case))


class Projection:
    def __init__(self):
        self.lock = threading.Lock()
        self.db = None
        self.selection = None

    def __del__(self):
        if self.db is not None:
            self.db.close()

    def initialize(self, profile):
        if self.db is not None:
            return
        self.selection = None
        db = sqlite3.connect('', check_same_thread=False, uri=True)
        db.row_factory = sqlite3.Row
        db.create_function('ordering', 1, lru_cache(maxsize=256)(sort_key))
        db.create_function('fold', 1, str.lower)
        try:
            db.executescript("""
                PRAGMA cache_size=-2048;
                PRAGMA temp_store=FILE;
                PRAGMA journal_mode=OFF;
            """)
            meta = audio_store.populate_projection(db, profile)
            db.execute("CREATE INDEX by_id ON movie(item)")
            if meta['settings']['kind'] == 'movie':
                db.executescript("""
                    CREATE INDEX by_movie ON member(pos);
                    CREATE INDEX by_collection ON member(key,pos);
                """)
            hints = meta.get('_projection', {})
            codes = set(hints.get('available', ()))
            if 'available' not in hints:
                for row in db.execute('SELECT DISTINCT langs FROM movie'):
                    codes.update(filter(None, row[0].split(',')))
            fields = ('title', 'library', 'series_title') if meta['settings']['kind'] == 'tv' else ('title', 'library')
            self.simple_fields = set()
            for name in fields:
                hint = 'simple' if name == 'title' else name
                if hint in hints:
                    if hints[hint]:
                        self.simple_fields.add(name)
                    continue
                # Libraries and series names repeat for every episode.
                source = 'movie' if name == 'title' else f'(SELECT DISTINCT {name} FROM movie)'
                if not db.execute(f"""SELECT 1 FROM {source} WHERE {name} GLOB '*[^ a-zA-Z0-9]*'
                                       OR instr({name},char(0)) LIMIT 1""").fetchone():
                    self.simple_fields.add(name)
            self.profile = {k: profile[k] for k in ('scope', 'id', 'snapshot')}
            self.warning = meta['collectionWarning']
            self.settings = meta['settings']
            self.tv = self.settings['kind'] == 'tv'
            self.codes = sorted(codes)
            self.db = db
        except BaseException:
            db.close()
            raise

    def select(self, query, profile):
        f = query['filters']
        excluded = query['excluded']
        selection = (profile['exclusions'], f, excluded, query['sort'], query['direction'])
        if self.selection == selection:
            return
        if self.selection and self.selection[:3] == selection[:3]:
            self.selection = None
            self._rank(query)
            self.selection = selection
            return
        self.selection = None
        db = self.db
        db.executescript("""
            DROP TABLE IF EXISTS rule;
            DROP TABLE IF EXISTS eligible;
            DROP TABLE IF EXISTS matches;
            DROP TABLE IF EXISTS groups;
            DROP TABLE IF EXISTS found;
            CREATE TABLE rule(key TEXT PRIMARY KEY, label, priority);
        """)
        self.absent = orphans.marks(exclusion_store.audio_key(profile)) if excluded else {}
        rules = sorted(profile['exclusions'].items(), key=lambda p: (sort_key(p[1]), sort_key(p[0])))
        db.executemany('INSERT INTO rule VALUES (?,?,?)', ((k, v, i) for i, (k, v) in enumerate(rules)))
        # Only excluded films need entries. A rule can cover multiple libraries.
        db.execute('CREATE TABLE eligible(pos INTEGER PRIMARY KEY, direct, seq)')
        if rules:
            db.execute("""INSERT INTO eligible(pos,direct)
                SELECT pos,max(direct) FROM (
                    SELECT pos,1 direct FROM movie JOIN rule ON item=key
                    UNION ALL SELECT pos,0 FROM member JOIN rule USING(key)
                ) GROUP BY pos""")
        if excluded:
            # Traverse rules by priority, then title. Keep a shared film only once.
            episode_order = 'season IS NULL,season,number IS NULL,number,' if self.tv else ''
            db.execute(f"""WITH ordered AS (
                SELECT m.pos, row_number() OVER (
                    ORDER BY min(priority),{episode_order}ordering(title),ordering(library),m.pos) seq
                FROM movie m JOIN (
                    SELECT pos,priority FROM movie JOIN rule ON item=key
                    UNION ALL SELECT pos,priority FROM member JOIN rule USING(key)
                ) r USING(pos) GROUP BY m.pos)
                UPDATE eligible SET seq=(SELECT seq FROM ordered WHERE ordered.pos=eligible.pos)""")
        grouped = f['grouped'] is True or f['inconsistent']
        standalone = not self.tv and not grouped and f['grouped'] == 'standalone'
        params = dict(f, hidden=excluded, grouped=grouped, standalone=standalone, warning=self.warning,
                      query=f['query'].strip().lower(), languageCount=f.get('languageCount'))
        # Use the same filter expression for flat and collection views.
        source = """
              SELECT m.*, coalesce(e.seq,m.pos) seq, c.key, coalesce(c.name, m.title) heading, c.poster,
                     CASE WHEN c.key IS NULL THEN json_array(m.library,m.item)
                          ELSE json_array('',c.key) END gid
              FROM movie m LEFT JOIN eligible e USING(pos)
              LEFT JOIN member c ON :grouped AND c.pos=m.pos
              WHERE (e.pos IS NOT NULL)=:hidden
                AND (NOT :standalone OR NOT EXISTS (SELECT 1 FROM member WHERE pos=m.pos))
                AND (NOT :grouped OR c.key IS NOT NULL OR :warning)
                AND (NOT :hidden OR NOT :grouped OR e.direct OR c.key IN (SELECT key FROM rule))
            """
        if self.tv:
            rank = 'coalesce(e.seq,m.pos)' if excluded else 'm.pos'
            source = f"""
              SELECT m.*, {rank} seq, series_key key,
                     CASE WHEN :grouped THEN series_title ELSE title END heading, series_poster poster,
                     json_array(library, CASE WHEN :grouped THEN coalesce(series_key,item)
                                               ELSE item END) gid
              FROM movie m"""
            if excluded:
                source += ' JOIN eligible e USING(pos)'
            elif rules:
                source += ' WHERE m.pos NOT IN (SELECT pos FROM eligible)'
        elif not grouped and not excluded:
            # Flat pages only need positions. Avoid a membership lookup for
            # every movie, even when no collection filter is active.
            source = """SELECT m.*, m.pos seq, NULL key, m.title heading, NULL poster,
                        json_array(m.library,m.item) gid FROM movie m
                        WHERE (NOT :standalone OR NOT EXISTS (SELECT 1 FROM member WHERE pos=m.pos))"""
            if rules:
                source += ' AND m.pos NOT IN (SELECT pos FROM eligible)'
        text_match = """instr(fold(heading),:query) OR instr(fold(title),:query) OR
              (key IS NULL AND EXISTS (SELECT 1 FROM member x WHERE x.pos=candidates.pos
                    AND instr(fold(x.name),:query) AND (NOT :hidden OR item IN (SELECT key FROM rule)
                    OR x.key IN (SELECT key FROM rule))))"""
        # SQLite lower is ASCII-only. Preserve Python's Unicode semantics.
        title = 'lower' if 'title' in self.simple_fields else 'fold'
        if not self.tv and not grouped and not excluded:
            text_match = f"""instr({title}(title),:query) OR
                    pos IN (SELECT pos FROM member WHERE name IS NOT NULL AND instr(fold(name),:query))"""
        if self.tv:
            series = 'lower' if 'series_title' in self.simple_fields else 'fold'
            text_match = f"instr({title}(title),:query) OR instr({series}(series_title),:query)"
            if grouped and params['query']:
                # Only expand series that matched. The first eligible episode,
                # not necessarily a hit, still supplies the canonical heading.
                db.execute("CREATE TABLE found(gid PRIMARY KEY, identifier, lib, heading) WITHOUT ROWID")
                db.execute(f"""INSERT OR IGNORE INTO found
                    SELECT gid,coalesce(series_key,item),library,NULL FROM ({source})
                    WHERE {text_match}""", params)
                same_group = 'coalesce(x.series_key,x.item)=found.identifier AND x.library IS found.lib'
                db.execute(f"""UPDATE found SET heading=(
                    SELECT series_title FROM ({source}) x WHERE {same_group}
                    ORDER BY seq LIMIT 1)""", params)
                source = f"""SELECT x.pos,item,library,title,status,langs,unknown,missing,n,
                                    seq,key,poster,found.gid,series_title,found.heading
                             FROM found CROSS JOIN ({source}) x WHERE {same_group}"""
                text_match += f" OR instr({series}(heading),:query)"
        candidates = f"""
            WITH candidates AS ({source})
            SELECT pos,seq,gid,CASE WHEN :grouped THEN coalesce(key,item) ELSE item END exclusion,heading,poster,
              (:library='' OR library=:library) in_library,
              ((CASE WHEN :query='' THEN 1 ELSE {text_match} END)
                AND (:available='' OR instr(langs,','||:available||','))
                AND (:missing='' OR (NOT unknown AND NOT instr(langs,','||:missing||',')))
                AND (NOT :missingPreferred OR missing)
                AND (NOT :monolingual OR (NOT unknown AND n=1))
                AND (NOT :multilingualWithoutPreferred OR (n>=2 AND missing))
                AND (:languageCount IS NULL OR n=:languageCount)
                AND (NOT :unknown OR unknown)) hit,
              (:view IN ('matching','all') OR status=:view OR (:view='issues' AND status='undetermined')) included
            FROM candidates"""
        self.flat = not grouped and not excluded
        if self.flat:
            db.execute("""CREATE TABLE matches AS SELECT pos FROM (""" + candidates + """)
                          WHERE in_library AND hit AND included""", params)
            self._rank(query)
            count, issues, unknown = db.execute("""SELECT count(*),sum(status='issues'),sum(status='undetermined')
                FROM matches JOIN movie USING(pos)""").fetchone()
            self.totals = dict(total=count, collections=0, unavailable=False, count=count,
                               issues=issues or 0, undetermined=unknown or 0)
            self.selection = selection
            return
        db.execute('CREATE TABLE matches AS ' + candidates, params)
        db.execute('CREATE INDEX by_group ON matches(gid,seq)')
        db.execute("""CREATE TABLE groups(gid PRIMARY KEY, exclusion, title, year, count, shown, issues,
                      undetermined, inconsistent, status, library, first_pos, unavailable)""")
        db.execute("""INSERT INTO groups
            SELECT gid, exclusion, heading, min(year), count(*), sum(visible),
              sum(visible AND status='issues'), sum(visible AND status='undetermined'),
              count(DISTINCT CASE WHEN NOT unknown THEN signature END)>1,
              CASE WHEN max(status='issues') THEN 'issues'
                   WHEN max(status='undetermined') THEN 'undetermined' ELSE 'compliant' END,
              group_concat(DISTINCT CASE WHEN in_library THEN library END), min(seq), 0
            FROM (SELECT *,in_library AND included AND (hit OR :view='all') visible
                  FROM matches JOIN movie USING(pos))
            GROUP BY gid HAVING max(hit AND in_library) AND sum(visible)
            AND (NOT :inconsistent OR count(DISTINCT CASE WHEN NOT unknown THEN signature END)>1)""", params)
        if self.tv:
            db.execute("""UPDATE groups SET (title,year)=(
                SELECT heading,year FROM matches JOIN movie USING(pos)
                WHERE gid=groups.gid ORDER BY seq LIMIT 1)""")
        elif grouped:
            db.execute("""UPDATE groups SET library=(SELECT group_concat(library, ', ') FROM
                (SELECT DISTINCT m.library FROM matches a JOIN movie m USING(pos)
                 WHERE a.gid=groups.gid AND a.in_library ORDER BY m.library))""")
        if (excluded and not standalone and f['view'] in ('matching', 'all')
                and f.get('languageCount') is None and not any(f[k] for k in (
                    'library', 'available', 'missing', 'missingPreferred', 'monolingual',
                    'multilingualWithoutPreferred', 'unknown', 'inconsistent'))):
            db.execute("""INSERT INTO groups SELECT key,key,label,NULL,0,0,0,0,0,'undetermined','',
                          1000000000000+priority,1 FROM rule WHERE instr(fold(label),?)
                          AND NOT EXISTS (SELECT 1 FROM movie WHERE item=rule.key)
                          AND NOT EXISTS (SELECT 1 FROM member WHERE member.key=rule.key)""", (params['query'],))
        if excluded and f.get('orphans') is True:
            db.execute('DELETE FROM groups WHERE NOT unavailable')
            db.executemany('DELETE FROM groups WHERE gid=?', ((key,) for key, _ in rules if key not in self.absent))
        # With no active predicate every candidate is a hit. Avoid rewriting
        # the full temporary table on the first opening and on a plain sort.
        if (f['library'] or (f['view'] != 'all' and (
                params['query'] or params['languageCount'] is not None or any(f[k] for k in (
                    'available', 'missing', 'missingPreferred', 'monolingual',
                    'multilingualWithoutPreferred', 'unknown'))))):
            db.execute('UPDATE matches SET included=in_library AND included AND (hit OR ?)',
                       (f['view'] == 'all',))
        self._rank(query)
        totals = db.execute("""SELECT count(*),coalesce(sum(exclusion LIKE 'collection/%' AND NOT unavailable),0),
                            coalesce(max(unavailable),0) FROM groups""").fetchone()
        if self.tv:
            # An episode occurs once, while a movie can appear in several collections.
            count, issues, unknown = db.execute("""
                SELECT coalesce(sum(shown),0),sum(issues),sum(undetermined) FROM groups""").fetchone()
        else:
            count, issues, unknown = db.execute("""SELECT count(*),sum(status='issues'),sum(status='undetermined')
                  FROM movie WHERE pos IN (SELECT pos FROM matches JOIN groups USING(gid) WHERE included)""").fetchone()
        self.totals = dict(total=totals[0], collections=totals[1], unavailable=bool(totals[2]),
                           count=count, issues=issues or 0, undetermined=unknown or 0)
        self.selection = selection

    def _rank(self, query):
        db = self.db
        direction = 'DESC' if query['direction'] == 'desc' else 'ASC'

        def field(name, order='ASC'):
            field_name = 'series_title' if self.tv and not self.flat and name == 'title' else name
            if (self.flat or (self.tv and not query['excluded'])) and field_name in self.simple_fields:
                # Only spaces, ASCII letters and digits share the NOCASE order.
                # Binary descending places the lower-case letter first, like sort_key.
                case = 'DESC' if order == 'ASC' else 'ASC'
                return f'{name} COLLATE NOCASE {order}, {name} {case}'
            return f'ordering({name}) {order}'

        title = field('title') + ', ' + field('library')
        order = {'title': field('title', direction) + ', ' + field('library', direction),
                 'year': f'year IS NULL, year {direction}, {title}',
                 'issues': f'issues {direction}, {title}',
                 'library': field('library', direction) + ', ' + title}[query['sort']]
        db.execute('DROP TABLE IF EXISTS ranked')
        if self.flat:
            db.execute("""CREATE TABLE ranked AS SELECT pos FROM (
                SELECT pos,title,library,year,status='issues' issues FROM matches JOIN movie USING(pos)
            ) ORDER BY """ + order + ',pos')
        else:
            db.execute('CREATE TABLE ranked AS SELECT gid FROM groups ORDER BY ' + order + ',first_pos,gid')
            db.execute('CREATE UNIQUE INDEX ranked_id ON ranked(gid)')

    def scope(self, key):
        if self.tv and key.startswith('show/'):
            field = 'season_key' if '/season/' in key else 'coalesce(series_key,item)'
            rows = self.db.execute(f"""SELECT library,count(*) FROM movie WHERE {field}=?
                                       GROUP BY library ORDER BY library""", (key,))
        elif key.startswith('collection/'):
            rows = self.db.execute("""SELECT library,count(*) FROM member JOIN movie USING(pos)
                                      WHERE key=? GROUP BY library ORDER BY library""", (key,))
        else:
            rows = self.db.execute('SELECT library,count(*) FROM movie WHERE item=? GROUP BY library ORDER BY library',
                                   (key,))
        values = list(rows)
        return dict(libraries=[r[0] for r in values], count=sum(r[1] for r in values))

    def rule_scope(self, key):
        if key.startswith('show/'):
            return 'season' if '/season/' in key else 'show'
        if key.startswith('collection/'):
            return 'collection'
        return 'episode' if self.tv else 'movie'

    def tv_children(self, query, fetch):
        gid = query['group']
        row = self.db.execute('SELECT exclusion FROM groups WHERE gid=? AND NOT unavailable', (gid,)).fetchone()
        if not row or query.get('complete'):
            raise AudioAnalysisError('Invalid series.', 'filters')
        offset = query.get('offset', 0)
        if 'season' in query:
            positions = self.db.execute("""
                SELECT pos FROM matches JOIN movie USING(pos)
                WHERE gid=? AND included AND season IS ?
                ORDER BY number IS NULL,number,ordering(title),seq LIMIT 60 OFFSET ?
            """, (gid, query['season'], offset))
            rows = [self.item(item, query['excluded']) for item in fetch([r[0] for r in positions])]
            return dict(rows=rows, scopes=self.scopes([], rows))
        result = self.seasons(gid, row[0], offset)
        result['scopes'] = {s['key']: self.scope(s['key']) for s in result['seasons']}
        return result

    def seasons(self, gid, key, offset, limit=60):
        # Keep the season diagnostic stable even when only some episodes match.
        result = []
        for number, count, status, url in self.db.execute("""
                WITH headers AS (
                    SELECT season,sum(included) shown,
                           CASE WHEN max(status='issues') THEN 'issues'
                                WHEN max(status='undetermined') THEN 'undetermined' ELSE 'compliant' END diagnostic,
                           min(CASE WHEN included AND season_url IS NOT NULL THEN seq END) link
                    FROM matches JOIN movie USING(pos)
                    WHERE gid=? GROUP BY season HAVING sum(included)
                    ORDER BY season IS NULL,season LIMIT ? OFFSET ?
                )
                SELECT h.season,h.shown,h.diagnostic,t.season_url FROM headers h
                LEFT JOIN matches m ON m.gid=? AND m.seq=h.link
                LEFT JOIN movie t ON t.pos=m.pos
                ORDER BY h.season IS NULL,h.season
                """, (gid, limit, offset, gid)):
            season = str(number) if number is not None else 'unknown'
            result.append(dict(key=f'{key}/season/{season}', number=number, status=status,
                               webUrl=url, count=count, rows=[]))
        return dict(seasons=result)

    def show(self, entry, excluded):
        gid = entry['key']
        entry['webUrl'] = self.db.execute("""
            SELECT series_url FROM matches JOIN movie USING(pos)
            WHERE gid=? AND series_url IS NOT NULL ORDER BY seq LIMIT 1""", (gid,)).fetchone()
        if entry['webUrl']:
            entry['webUrl'] = entry['webUrl'][0]
        if excluded:
            seasons, episodes = self.db.execute("""
                SELECT count(DISTINCT CASE WHEN season_key IN (SELECT key FROM rule) THEN season_key END),
                       sum(item IN (SELECT key FROM rule))
                FROM matches JOIN movie USING(pos)
                WHERE gid=? AND included""", (gid,)).fetchone()
            entry.update(excludedSeasons=seasons if entry['exclusion'].startswith('show/') else 0,
                         excludedEpisodes=episodes)

    def item(self, item, excluded):
        if excluded:
            keys = ['item/' + item['id'], *('collection/' + c['id'] for c in item['collections'])]
            rules = self.selection[0]
            if self.tv:
                keys.extend(key for key, _ in audio_store.group_labels(item))
                summary = {k: item.get(k) for k in ('seriesTitle', 'season')}
                item['rules'] = [dict(key=k, label=rules[k], scope=self.rule_scope(k),
                                      posterUrl=None, rows=[summary] if k.startswith('item/') else [], libraries=[])
                                 for k in sorted((k for k in keys if k in rules),
                                                 key=lambda k: (sort_key(rules[k]), sort_key(k)))]
                return item
            direct = keys[0] in rules
            if not direct:
                item['collections'] = [c for c in item['collections'] if 'collection/' + c['id'] in rules]
            item['rules'] = [dict(key=k, label=rules[k], scope='movie' if k.startswith('item/') else 'collection',
                                  posterUrl=None, rows=[], libraries=[]) for k in sorted(
                                      (k for k in keys if k in rules), key=lambda k: (sort_key(rules[k]), sort_key(k)))]
        return item

    def children(self, fetch, gid, excluded, offset=0, complete=False, limit=60):
        rows = self.db.execute("""SELECT pos FROM matches
            WHERE gid=? AND (included OR ?) ORDER BY seq LIMIT ? OFFSET ?""", (gid, complete, limit, offset))
        return [self.item(item, excluded) for item in fetch([r[0] for r in rows])]

    def scopes(self, groups, rows):
        keys = {g['exclusion'] for g in groups}
        for item in rows:
            keys.add('item/' + item['id'])
            keys.update(rule['key'] for rule in item.get('rules', ()))
        return {key: self.scope(key) for key in keys}

    def _films(self, fetch, page, size):
        positions = [r[0] for r in self.db.execute('SELECT pos FROM ranked WHERE rowid>? ORDER BY rowid LIMIT ?',
                                                   ((page - 1) * size, size))]
        groups = []
        for item in fetch(positions):
            key = 'item/' + item['id']
            library = item['library']
            groups.append(dict(key=json.dumps([library, key], ensure_ascii=False, separators=(',', ':')),
                               exclusion=key, libraries=[library], languages=sorted(set(item['languages'])),
                               rows=[item], collectionRows=[], seasons=[], webUrl=None, posterUrl=item.get('posterUrl'),
                               title=item['title'], library=library, year=item['year'], status=item['status'],
                               count=1, shown=1, issues=int(item['status'] == 'issues'),
                               undetermined=int(item['status'] == 'undetermined'), inconsistent=False))
        return dict(self.totals, groups=groups, page=page, codes=self.codes, scopes=self.scopes(groups, ()))

    def page(self, query):
        with audio_store.row_reader(self.profile, with_links=True) as (fetch, links):
            result = self._page(query, fetch)
            if self.tv:
                self._resolve_links(result, links)
            return result

    @staticmethod
    def _resolve_links(result, links):
        # Legacy projections hold literal URLs. Indexed ones hold positions
        # (including zero), never expose these references to the client.
        fields = [(season, 'webUrl', 2) for season in result.get('seasons', ())]
        for group in result.get('groups', ()):
            fields.extend(((group, 'posterUrl', 0), (group, 'webUrl', 1)))
            fields.extend((season, 'webUrl', 2) for season in group['seasons'])
        refs = {item[field] for item, field, _ in fields if type(item.get(field)) is int}
        if refs:
            values = links(refs)
            for item, field, column in fields:
                if type(item.get(field)) is int:
                    value = values[item[field]][column]
                    if not isinstance(value, str):
                        raise sqlite3.DatabaseError('Invalid audio link reference')
                    item[field] = value

    def _page(self, query, fetch):
        if 'group' in query:
            if self.flat:
                raise AudioAnalysisError('Invalid collection.', 'filters')
            if self.tv:
                return self.tv_children(query, fetch)
            rows = self.children(fetch, query['group'], query['excluded'], query.get('offset', 0),
                                 query.get('complete', False))
            return dict(rows=rows, scopes=self.scopes([], rows))
        size = 60 if query['display'] == 'cards' else 50
        page = min(query['page'], max(1, (self.totals['total'] + size - 1) // size))
        if self.flat:
            return self._films(fetch, page, size)
        groups = []
        budget = 600
        for g in self.db.execute("""SELECT g.* FROM ranked r JOIN groups g USING(gid)
                                 WHERE r.rowid>? ORDER BY r.rowid LIMIT ?""",
                                 ((page - 1) * size, size)):
            gid, key = g['gid'], g['exclusion']
            limit = max(3, min(60, budget - (size - len(groups)) * 3))
            rows = [] if self.tv and key.startswith('show/') else self.children(
                fetch, gid, query['excluded'], limit=limit)
            budget -= len(rows)
            libs, languages = set(), set()
            for lib, langs in self.db.execute("""SELECT DISTINCT library,langs FROM matches JOIN movie USING(pos)
                                                  WHERE gid=?""", (gid,)):
                libs.add(lib)
                languages.update(filter(None, langs.split(',')))
            poster = self.db.execute("""SELECT poster FROM matches WHERE gid=? AND poster IS NOT NULL
                                        ORDER BY seq LIMIT 1""", (gid,)).fetchone()
            entry = dict(key=gid, exclusion=key, libraries=sorted(libs), languages=sorted(languages),
                         rows=rows, collectionRows=[], seasons=[], webUrl=None,
                         posterUrl=poster[0] if poster else None)
            for name in ('title', 'library', 'year', 'status', 'count', 'shown', 'issues', 'undetermined', 'inconsistent'):
                entry[name] = g[name]
            entry['inconsistent'] = bool(g['inconsistent'])
            if g['unavailable']:
                entry['unavailable'] = dict(key=key, orphanedAt=self.absent.get(key), label=g['title'], rows=[], libraries=[], posterUrl=None,
                                            scope=self.rule_scope(key))
            elif self.tv:
                self.show(entry, query['excluded'])
            elif key.startswith('item/'):
                entry['posterUrl'] = rows[0].get('posterUrl')
            if self.tv and not g['unavailable'] and (query['filters']['grouped'] is True
                                                     or query['filters']['inconsistent']):
                headers = self.seasons(gid, key, 0, limit)
                entry['seasons'] = headers['seasons']
                budget -= len(entry['seasons'])
            groups.append(entry)
        scopes = self.scopes(groups, (item for group in groups for item in group['rows']))
        for group in groups:
            for season in group['seasons']:
                scopes[season['key']] = self.scope(season['key'])
        if self.tv and query.get('inline') is True:
            remaining = 512 * 1024
            for group in groups:
                for season in group['seasons']:
                    if remaining <= 0:
                        break
                    detail = self.tv_children(dict(query, group=group['key'], season=season['number']), fetch)
                    remaining -= len(json.dumps(detail))
                    if remaining >= 0:
                        # Account for the original data, irrespective of wire format.
                        inline_episodes(season, detail['rows'], query.get('compact') is True)
                        scopes.update(detail['scopes'])
        return dict(self.totals, groups=groups, page=page, codes=self.codes, scopes=scopes)

    def export(self, excluded):
        # Deduplicate by library + id, keeping the first occurrence in display order.
        sql = 'SELECT pos FROM ranked ORDER BY rowid' if self.flat else """
            SELECT a.pos FROM ranked g JOIN matches a USING(gid)
            WHERE a.included GROUP BY a.pos ORDER BY min(g.rowid), a.seq"""
        positions = (row[0] for row in self.db.execute(sql))
        with audio_store.row_reader(self.profile) as fetch:
            while batch := list(islice(positions, audio_store.BATCH_SIZE)):
                for item in fetch(batch):
                    yield self.item(item, excluded)


class ProjectionCache:
    """Hold only the current generation per profile. Active readers own a reference."""
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = OrderedDict()

    def __call__(self, scope, profile_id, snapshot):
        key = (scope, profile_id)
        with self.lock:
            previous = self.entries.get(key)
            if not previous or previous[0] != snapshot:
                self.entries[key] = (snapshot, Projection())
            self.entries.move_to_end(key)
            if len(self.entries) > 2:
                self.entries.popitem(last=False)
            return self.entries[key][1]

    def retire(self, scope, profile_id, keep=None):
        key = (scope, profile_id)
        with self.lock:
            current = self.entries.get(key)
            if current and current[0] != keep:
                del self.entries[key]

    def cache_clear(self):
        with self.lock:
            self.entries.clear()


projection = ProjectionCache()


def export_file(index, query):
    from app.services import history_export
    labels = query.get('labels')
    languages = query.get('languages')
    columns = query.get('columns')
    excluded = query['excluded']
    required = ('version', 'compliant', 'issues', 'undetermined', 'missingNames', 'noKnownLanguage',
                'notMultilingual', 'needsLanguages', 'metadataUnavailable', 'unspecifiedLanguage',
                'untitled', 'unnamedCollection')
    if index.tv:
        required += ('season', 'specials', 'unknownSeason', 'unknownShow')
    if (not isinstance(labels, dict) or not all(isinstance(labels.get(k), str) and len(labels[k]) <= 256
                                                for k in required)
            or not isinstance(languages, dict) or not all(isinstance(v, str) and len(v) <= 128 for v in languages.values())
            or not isinstance(columns, list) or len(columns) != (9 if index.tv else 7) + excluded
            or not all(isinstance(c, str) and len(c) <= 128 for c in columns)
            or query.get('language') not in ('en', 'fr')):
        raise AudioAnalysisError('Invalid export.', 'filters')

    def names(codes):
        return ', '.join(languages.get(c, c) for c in codes) or labels['noKnownLanguage']

    def version(i, row):
        resolution = f" ({row['height']}p)" if row.get('height') else ''
        number = labels['version'].replace('#', str(i))
        return f"{number}{resolution}: {names(row['languages'])} ({labels[row['status']]})"

    def rule_label(rule):
        import re
        label = rule['label']
        if rule['scope'] == 'collection':
            stripped = re.sub(r'^(?:collection|franchise)\s*[:·–—-]\s*', '', label, flags=re.I)
            stripped = re.sub(r'\s+(?:[·–—-]\s*)?(?:collection|franchise)$', '', stripped, flags=re.I)
            return stripped.strip() or label or labels['unnamedCollection']
        if rule['scope'] in ('season', 'episode'):
            episode = rule['rows'][0] if rule['rows'] else {}
            number = (rule['key'].split('/')[-1] if rule['scope'] == 'season' else episode.get('season'))
            season = (labels['unknownSeason'] if number in (None, 'unknown') else
                      labels['specials'] if str(number) == '0' else labels['season'].replace('#', str(number)))
            if rule['scope'] == 'season':
                name = re.sub(r' · (Season \d+|Unknown season)$', '', label)
                return (name or labels['unknownShow']) + ' · ' + season
            if episode.get('seriesTitle'):
                return ' · '.join([episode['seriesTitle'], season, label or labels['untitled']])
        return label or labels['unknownShow' if rule['scope'] == 'show' else 'untitled']

    def rows():
        minimum = max(index.settings['minimum'], 2 if index.settings['multilingual'] else 1)
        for item in index.export(excluded):
            details = []
            if item['missing']:
                details.append(labels['missingNames'].replace('#', names(item['missing'])))
            if item['belowMinimum']:
                details.append(labels['notMultilingual'] if minimum == 2 and len(item['languages']) == 1
                               else labels['needsLanguages'].replace('#', str(minimum)))
            if item['unknown']:
                details.append(labels['metadataUnavailable' if item['unknown'] == 'unavailable' else 'unspecifiedLanguage'])
            values = [item['title'], item['year'] if item['year'] is not None else '', item['library'],
                      ', '.join(c['name'] for c in item['collections'] if c['name']),
                      ' | '.join(version(i, v) for i, v in enumerate(item.get('versions') or [], 1))
                      or names(item['languages']), labels[item['status']], ' · '.join(details)]
            if index.tv:
                values[3:4] = [item.get('seriesTitle') or '', *(
                    item[k] if item[k] is not None else '' for k in ('season', 'episode'))]
            if excluded:
                values.append(' | '.join(map(rule_label, item['rules'])))
            yield values

    return history_export.export_file(columns, rows(), query['format'], 'Audio')
