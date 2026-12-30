import json
import logging
import os
import sqlite3
import threading
import weakref
from collections.abc import Callable
from contextvars import copy_context
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from app.models.language import normalize_language
from app.services import config_store, legacy_cache, scan_history, movie_store, tv_store
from app.services.redaction import redact_sensitive_text
from app.services.scan_progress import ScanProgressTracker, gap_scan_warning, persist_gap_scan

logger = logging.getLogger(__name__)

# Parallel TheTVDB lookups during a scan. Each owned series and each franchise
# member needs its own /series/{id}/extended call; fetching them concurrently
# turns a multi-minute serial crawl into seconds. Kept modest to stay friendly
# to TheTVDB's rate limits.
_SCAN_WORKERS = 8

CONFIG_KEY = 'tvdb'
DEFAULT_TIMEOUT = 15

_CACHE_FILE_NAME = 'tvdb_cache.json'

# Franchise lists and series metadata change rarely, so cache for a week to
# keep repeat scans near-instant while still picking up new franchise entries.
_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
# Tokens are valid for ~1 month; refresh well before that. Re-login also
# happens automatically on any 401.
_TOKEN_TTL_SECONDS = 20 * 24 * 60 * 60
_CUSTOM_LIST_LIMIT = 25

_PREFERENCE_TO_TVDB_LANGUAGE = {
    'en': 'eng', 'es': 'spa', 'fr': 'fra', 'de': 'deu', 'it': 'ita',
    'pt': 'por', 'ja': 'jpn', 'ko': 'kor', 'zh': 'zho', 'ru': 'rus',
    'nl': 'nld', 'sv': 'swe', 'da': 'dan', 'no': 'nor', 'pl': 'pol',
}


class TvdbScanError(RuntimeError):
    """Required TheTVDB data could not be retrieved."""

    def __init__(self, message: str, *, authentication_failed: bool = False):
        super().__init__(message)
        self.authentication_failed = authentication_failed


@dataclass
class TvdbFranchiseScanResult:
    gaps: list[dict] = field(default_factory=list)
    warning: str = ''
    checked_count: int = 0
    unchecked_count: int = 0


class TvdbService:
    """TheTVDB v4 wrapper for TV franchise gap-finding (issue #10).

    Works exactly like the movie collection logic: for each owned series we
    read its official franchise "lists" (TheTVDB returns these directly on the
    series extended record, the TV analogue of TMDB's belongs_to_collection),
    fetch each list's member series, and report the ones not in the library.
    All TheTVDB responses are cached so repeat scans are near-instant.
    """

    def __init__(self, base_url: str):
        self._base_url = base_url.rstrip('/')
        self._language = self._preferred_language()

        # Shared HTTP session: connection pooling + keep-alive so the many
        # concurrent TheTVDB calls in a scan reuse connections instead of paying
        # a fresh TLS handshake each. pool_maxsize matches the scan worker count.
        self._session = requests.Session()
        _adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=_SCAN_WORKERS)
        self._session.mount('https://', _adapter)  # TheTVDB is HTTPS-only

        # Auth token cache (in-memory only — cheap to regenerate on restart).
        self._token: str | None = None
        self._token_at: float = 0.0
        self._auth_lock = threading.Lock()

        # Small write buffers in front of the per-record SQLite cache.
        #   _series_cache:  series_id -> {name, year, image, slug, lists:[list base dicts]}
        #   _list_cache:    list_id   -> {name, image, url, series:[member series ids]}
        self._cache_lock = threading.Lock()
        self._series_cache: dict[int, dict] = {}
        self._list_cache: dict[int, dict] = {}
        self._series_ts: dict[int, float] = {}
        self._list_ts: dict[int, float] = {}
        self._cache_file = os.path.join(config_store.data_dir(), _CACHE_FILE_NAME)
        self._epoch = 0
        self._disk = None
        self._load_cache()

        # Scan progress, mirroring TmdbService so the frontend polls it the
        # same way it polls the movie scan. Three progress phases (shows,
        # franchises, titles) keep the bar moving across the scan.
        self._scan = ScanProgressTracker(
            extra_fields={'phase': 'shows', 'current_show': '', 'franchises_found': 0, 'scan_warning': ''},
            seed_key='last_tv_scan_tvdb',
            seed_provider='tvdb',
        )

    # -- Config --

    def get_config(self) -> dict:
        saved = config_store.get(CONFIG_KEY, {}) or {}
        return {
            'enabled': bool(saved.get('api_key')),
            'api_key': saved.get('api_key', ''),
            'pin': saved.get('pin', ''),
            'language': self._language,
        }

    def save_config(self, data: dict) -> dict:
        cleaned = {
            'api_key': (data.get('api_key') or '').strip(),
            'pin': (data.get('pin') or '').strip(),
        }
        config_store.put(CONFIG_KEY, cleaned)
        with self._auth_lock:
            self._token = None
            self._token_at = 0.0
        return self.get_config()

    @staticmethod
    def _preferred_language() -> str:
        language = normalize_language((config_store.get('preferences', {}) or {}).get('language'))
        return _PREFERENCE_TO_TVDB_LANGUAGE.get(language, 'eng')

    def reload_preferences(self) -> None:
        language = self._preferred_language()
        if language == self._language:
            return
        self._language = language
        # Series and list names/summaries are localized, so entries from the
        # previous language must never leak into new scans.
        self.clear_cache()

    def clear_config(self) -> None:
        config_store.remove(CONFIG_KEY)
        with self._auth_lock:
            self._token = None
            self._token_at = 0.0

    @property
    def is_configured(self) -> bool:
        cfg = config_store.get(CONFIG_KEY, {}) or {}
        return bool(cfg.get('api_key'))

    # -- Auth --

    def _login(self, api_key: str, pin: str | None) -> tuple[str | None, str | None]:
        """Exchange an API key (+ optional subscriber PIN) for a bearer token."""
        payload: dict = {'apikey': api_key}
        if pin:
            payload['pin'] = pin
        try:
            resp = self._session.post(
                f'{self._base_url}/login', json=payload, timeout=DEFAULT_TIMEOUT, allow_redirects=False,
            )
        except requests.exceptions.RequestException as e:
            return None, f'Connection failed: {e}'

        if 300 <= resp.status_code < 400:
            return None, f'TheTVDB login returned an unexpected redirect (HTTP {resp.status_code}).'

        if resp.status_code == 200:
            token = (resp.json().get('data') or {}).get('token')
            if token:
                return token, None
            return None, 'TheTVDB login returned no token'

        # Surface TheTVDB's own message (e.g. "pin required", "pin invalid") so
        # the user knows a subscriber PIN is needed for user-supported keys.
        api_message = ''
        try:
            api_message = (resp.json() or {}).get('message', '') or ''
        except ValueError:
            pass

        if 'pin' in api_message.lower():
            return None, (
                'This is a user-supported key, which requires your TheTVDB '
                'subscriber PIN (Dashboard → Account → Subscription).'
            )
        if resp.status_code == 401:
            return None, api_message or 'Invalid API key or PIN'
        return None, api_message or f'TheTVDB returned HTTP {resp.status_code}'

    def _get_token(self, force: bool = False) -> str | None:
        with self._auth_lock:
            if not force and self._token and (time.time() - self._token_at) < _TOKEN_TTL_SECONDS:
                return self._token
            cfg = config_store.get(CONFIG_KEY, {}) or {}
            api_key = cfg.get('api_key')
            if not api_key:
                return None
            token, error = self._login(api_key, cfg.get('pin'))
            if token:
                self._token = token
                self._token_at = time.time()
            else:
                logger.warning("TheTVDB login failed: %s", redact_sensitive_text(error or 'authentication unavailable'))
                self._token = None
            return self._token

    def _request(
        self, path: str, params: dict | None = None, *, required: bool = False,
    ) -> requests.Response | None:
        """Authenticated GET against the TVDB API with one auto re-auth on 401."""
        token = self._get_token()
        if not token:
            if required:
                raise TvdbScanError('authentication unavailable', authentication_failed=True)
            return None
        url = f'{self._base_url}{path}'
        for attempt in (1, 2):
            try:
                resp = self._session.get(
                    url,
                    headers={'Authorization': f'Bearer {token}'},
                    params=params,
                    timeout=DEFAULT_TIMEOUT,
                    allow_redirects=False,
                )
            except requests.exceptions.RequestException as e:
                logger.warning("TheTVDB request to %s failed (%s)", path, type(e).__name__)
                if required:
                    reason = 'request timed out' if isinstance(e, requests.Timeout) else 'connection unavailable'
                    raise TvdbScanError(reason) from None
                return None
            if 300 <= resp.status_code < 400:
                logger.warning('TheTVDB returned an unexpected redirect (HTTP %d).', resp.status_code)
                if required:
                    raise TvdbScanError(f'unexpected redirect (HTTP {resp.status_code})')
                return None
            if resp.status_code == 401 and attempt == 1:
                token = self._get_token(force=True)
                if not token:
                    return resp
                continue
            return resp
        return None

    def test_connection(self, api_key: str, pin: str | None) -> tuple[bool, str]:
        if not api_key:
            return False, 'API key is required'
        token, error = self._login(api_key, pin)
        if token:
            return True, 'Connected to TheTVDB'
        return False, error or 'Connection failed'

    # -- Persistent cache --

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._epoch += 1
            if self._disk:
                try:
                    with self._disk:
                        self._disk.execute('DELETE FROM members')
                        self._disk.execute('DELETE FROM entries')
                except sqlite3.Error:
                    self._disable_disk()
            self._series_cache.clear()
            self._list_cache.clear()
            self._series_ts.clear()
            self._list_ts.clear()
        try:
            os.remove(self._cache_file)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Failed to remove TVDB cache file: %s", e)

    def _disable_disk(self):
        logger.warning('TheTVDB cache unavailable. Continuing without disk cache.')
        if self._disk:
            self._close_disk()
            self._disk = None

    def _load_cache(self) -> None:
        try:
            path = config_store.cache_path('tvdb_metadata.sqlite3')
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
            self._disk = sqlite3.connect(path, timeout=3, check_same_thread=False)
            self._close_disk = weakref.finalize(self, self._disk.close)
            if self._disk.execute('PRAGMA user_version').fetchone()[0] not in (0, 1):
                raise sqlite3.DatabaseError('Unknown TheTVDB cache version')
            with self._disk:
                self._disk.execute("""CREATE TABLE IF NOT EXISTS entries (
                    kind TEXT, id INTEGER, language TEXT, at REAL, payload TEXT,
                    PRIMARY KEY(kind,id)) WITHOUT ROWID""")
                self._disk.execute("""CREATE TABLE IF NOT EXISTS members (
                    gid INTEGER, pos INTEGER, sid INTEGER, PRIMARY KEY(gid,pos)) WITHOUT ROWID""")
                self._disk.execute('PRAGMA user_version=1')
                self._disk.execute('DELETE FROM entries WHERE language<>? OR at<?',
                                   (self._language, time.time() - _CACHE_TTL_SECONDS))
                self._disk.execute("DELETE FROM members WHERE gid NOT IN (SELECT id FROM entries WHERE kind='lists')")
            if self._disk.execute('SELECT 1 FROM entries LIMIT 1').fetchone():
                for kind, cache, dates in self._buffers():
                    if kind != 'series':
                        continue
                    for key, stamp, payload in self._disk.execute(
                        'SELECT id,at,payload FROM entries WHERE kind=? AND length(payload)<16384 LIMIT 64', (kind,)
                    ):
                        cache[key] = self._decode(kind, key, payload)
                        dates[key] = stamp
        except (sqlite3.Error, OSError, ValueError):
            self._disable_disk()
            return
        data, stamp = legacy_cache.load(self._cache_file, ('series', 'lists'))
        if data is None:
            return
        if data.get('language', 'eng') != self._language:
            legacy_cache.retire(self._cache_file, stamp, self._disk)
            return
        now = time.time()
        for src_key, dest, ts_dest in (
            ('series', self._series_cache, self._series_ts),
            ('lists', self._list_cache, self._list_ts),
        ):
            for raw_key, entry in (data.get(src_key) or {}).items():
                if not isinstance(entry, dict):
                    continue
                ts = entry.get('at')
                if not isinstance(ts, (int, float)) or now - ts > _CACHE_TTL_SECONDS:
                    continue
                value = entry.get('value')
                if not isinstance(value, dict):
                    continue
                if src_key == 'lists' and not isinstance(value.get('series', []), list):
                    return
                try:
                    key = int(raw_key)
                except (TypeError, ValueError):
                    continue
                if self._disk is None:
                    return
                try:
                    existing = self._disk.execute('SELECT at FROM entries WHERE kind=? AND id=?',
                                                  (src_key, key)).fetchone()
                except (sqlite3.Error, OverflowError):
                    return
                if existing and existing[0] >= ts:
                    continue
                dest[key] = value
                ts_dest[key] = ts
                if len(dest) >= 256:
                    self._flush_cache(evict=True)
        self._flush_cache(evict=True)
        legacy_cache.retire(self._cache_file, stamp, self._disk)

    def _buffers(self):
        return (('series', self._series_cache, self._series_ts), ('lists', self._list_cache, self._list_ts))

    def _decode(self, kind, key, payload):
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError('Invalid TheTVDB cache record')
        if kind == 'lists' and 'memberCount' in data:
            # Snapshot before releasing the cache lock so clear_cache cannot
            # invalidate the remaining pages of an active scan.
            rows = movie_store.Rows.from_encoded(self._disk.execute(
                'SELECT CAST(sid AS TEXT) FROM members WHERE gid=? ORDER BY pos', (key,)))
            if len(rows) != data.pop('memberCount'):
                raise ValueError('Incomplete franchise list')
            data['series'] = rows
        return data

    def _encode(self, kind, key, value):
        if kind == 'lists':
            self._disk.execute('DELETE FROM members WHERE gid=?', (key,))
            members = value.get('series', ())
            if len(members) >= movie_store.BATCH or isinstance(members, movie_store.Rows):
                self._disk.executemany('INSERT INTO members VALUES (?,?,?)',
                                       ((key, i, sid) for i, sid in enumerate(members)))
                value = dict(value, memberCount=len(members))
                del value['series']
        return json.dumps(value)

    def _flush_cache(self, *, evict=False):
        if self._disk:
            try:
                now = time.time()
                with self._disk:
                    for kind, cache, dates in self._buffers():
                        self._disk.executemany('INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?)', (
                            (kind, key, self._language, dates.setdefault(key, now), self._encode(kind, key, value))
                            for key, value in cache.items()
                        ))
            except (sqlite3.Error, OverflowError):
                self._disable_disk()
        if evict:
            for _, cache, dates in self._buffers():
                cache.clear()
                dates.clear()

    def _save_cache(self) -> None:
        with self._cache_lock:
            self._flush_cache()

    def _cached(self, kind, key):
        _, cache, dates = self._buffers()[0 if kind == 'series' else 1]
        cutoff = time.time() - _CACHE_TTL_SECONDS
        if key in cache and dates.get(key, cutoff) >= cutoff:
            return cache[key]
        if self._disk:
            try:
                row = self._disk.execute(
                    'SELECT payload FROM entries WHERE kind=? AND id=? AND language=? AND at>=?',
                    (kind, key, self._language, cutoff)).fetchone()
                if row:
                    return self._decode(kind, key, row[0])
            except (sqlite3.Error, ValueError, OverflowError):
                self._disable_disk()
        return None

    def _scan_hits(self, kind, ids):
        with self._cache_lock:
            _, cache, dates = self._buffers()[0 if kind == 'series' else 1]
            cutoff = time.time() - _CACHE_TTL_SECONDS
            hits = {key: cache[key] for key in ids if key in cache and dates.get(key, cutoff) >= cutoff}
            missing = [key for key in ids if key not in hits]
            if self._disk and missing:
                marks = ','.join('?' for _ in missing)
                try:
                    rows = self._disk.execute(
                        f'SELECT id,payload FROM entries WHERE kind=? AND language=? AND at>=? AND id IN ({marks})',
                        (kind, self._language, cutoff, *missing))
                    hits.update((key, self._decode(kind, key, payload)) for key, payload in rows)
                except (sqlite3.Error, ValueError, OverflowError):
                    self._disable_disk()
            if kind == 'series':
                return {k: v for k, v in hits.items() if self._current_series(v)}
            return hits

    @staticmethod
    def _current_series(value):
        return (value is not None and 'firstAired' in value
                and all('score' in item for item in value.get('lists', [])))

    def _remember(self, kind, key, value, epoch):
        if self._epoch != epoch:
            return
        _, cache, dates = self._buffers()[0 if kind == 'series' else 1]
        cache[key] = value
        dates[key] = time.time()
        if (len(cache) >= 256 or isinstance(value.get('series'), movie_store.Rows)
                or len(value.get('lists', ())) >= movie_store.BATCH):
            self._flush_cache(evict=True)

    # -- TheTVDB lookups (cached) --

    @staticmethod
    def _response_data(response: requests.Response):
        try:
            payload = response.json()
        except ValueError:
            return None
        return payload.get('data') if isinstance(payload, dict) else None

    def _extended_data(
        self, path: str, entries_key: str, *, required: bool, params: dict | None = None,
    ) -> dict | None:
        response = self._request(path, params=params, required=required)
        if response is None:
            error = 'no response available'
        elif response.status_code != 200:
            if required and response.status_code in (401, 403):
                raise TvdbScanError(f'HTTP {response.status_code}', authentication_failed=True)
            error = f'HTTP {response.status_code}'
        else:
            data = self._response_data(response)
            if isinstance(data, dict) and data:
                entries = data.get(entries_key)
                if entries is None or (
                    isinstance(entries, list) and all(isinstance(entry, dict) for entry in entries)
                ):
                    return data
            error = 'invalid response'
        if required:
            raise TvdbScanError(error)
        return None

    def _translation(self, path: str) -> dict:
        """Return translated text when available; callers retain base fields."""
        if getattr(self, '_language', 'eng') == 'eng':
            return {}
        resp = self._request(f'{path}/translations/{self._language}')
        if resp is None or resp.status_code != 200:
            return {}
        data = self._response_data(resp)
        if isinstance(data, list):
            data = next((item for item in data if isinstance(item, dict)), {})
        return data if isinstance(data, dict) else {}

    def _get_series_extended(self, series_id: int, *, required: bool = False, checked=False) -> dict | None:
        """Fetch a series' extended record (metadata + franchise lists), cached.

        Returns {name, year, image, slug, lists:[list base dicts]}.
        """
        with self._cache_lock:
            epoch = self._epoch
            cached = None if checked else self._cached('series', series_id)
            # Re-fetch older entries missing release dates or list popularity.
            if self._current_series(cached):
                return cached

        data = self._extended_data(
            f'/series/{series_id}/extended', 'lists', required=required, params={'short': 'true'},
        )
        if data is None:
            return None
        translated = self._translation(f'/series/{series_id}')
        first_aired = data.get('firstAired') or ''
        meta = {
            'name': translated.get('name') or data.get('name', 'Unknown'),
            'year': data.get('year') or (first_aired[:4] if first_aired else None),
            'firstAired': first_aired,
            'image': data.get('image'),
            'slug': data.get('slug'),
            'overview': translated.get('overview') or data.get('overview', ''),
            'lists': [
                {
                    'id': lst.get('id'),
                    'name': lst.get('name', 'Unknown franchise'),
                    'image': lst.get('image'),
                    'url': lst.get('url'),
                    'isOfficial': bool(lst.get('isOfficial')),
                    'score': lst.get('score') or 0,
                }
                for lst in (data.get('lists') or [])
                if lst.get('id') is not None
            ],
        }
        with self._cache_lock:
            self._remember('series', series_id, meta, epoch)
        return meta

    def _get_list_members(self, list_id: int, *, required: bool = False, checked=False) -> dict | None:
        """Fetch a franchise list's member series IDs (+ list metadata), cached."""
        with self._cache_lock:
            epoch = self._epoch
            cached = None if checked else self._cached('lists', list_id)
            if cached is not None:
                return cached

        data = self._extended_data(f'/lists/{list_id}/extended', 'entities', required=required)
        if data is None:
            return None
        translated = self._translation(f'/lists/{list_id}')
        entities = data.get('entities') or []
        ids = (item.get('seriesId') for item in entities)
        valid = (sid for sid in ids if isinstance(sid, int) and sid > 0)
        if len(entities) < movie_store.BATCH:
            series_ids = list(dict.fromkeys(valid))
        else:
            series_ids = movie_store.Rows()
            with series_ids.db:
                series_ids.db.execute('CREATE UNIQUE INDEX unique_id ON records(payload)')
                series_ids.db.executemany('INSERT OR IGNORE INTO records(payload) VALUES (?)',
                                          ((str(int(sid)),) for sid in valid))
                series_ids.count = series_ids.db.total_changes
        info = {
            'name': translated.get('name') or data.get('name', 'Unknown franchise'),
            'image': data.get('image'),
            'url': data.get('url'),
            'series': series_ids,
        }
        with self._cache_lock:
            self._remember('lists', list_id, info, epoch)
        return info

    # -- Gap-finding --

    def find_franchise_gaps(
        self,
        owned_shows: list[dict],
        owned_series_ids: set[int],
        show_existing: bool = False,
        generation: int | None = None,
    ) -> TvdbFranchiseScanResult:
        """For each owned series, find official franchise members not in the library.

        TheTVDB lookups are issued concurrently so a large library scans in
        seconds rather than minutes. Progress spans three phases (owned-show
        lookups, franchise-member lists, member metadata) so the bar keeps
        moving instead of stalling at 100% during the back half.
        """
        with closing(movie_store.workspace()) as db:
            return self._scan_lists(db, owned_shows, owned_series_ids, show_existing, generation)

    def _scan_lists(self, db, shows, owned, show_existing, generation):
        results = tv_store.Results(db)
        db.executescript("""
            CREATE TABLE seeds (id INTEGER PRIMARY KEY, label, libraries, failed DEFAULT 0);
            CREATE TABLE groups_found (id INTEGER PRIMARY KEY, label, title, position);
            CREATE TABLE links (gid, sid, PRIMARY KEY(gid,sid)) WITHOUT ROWID;
            CREATE TABLE members (gid, sid);
            CREATE INDEX by_member ON members(sid, gid);
            CREATE INDEX by_list ON members(gid);
            CREATE TABLE metadata (id INTEGER PRIMARY KEY, payload);
            CREATE TABLE unchecked (id INTEGER PRIMARY KEY);
        """)
        for page in movie_store.batches(shows):
            rows = [(s['tvdbId'], s.get('name') or '', json.dumps(s.get('libraries') or []))
                    for s in page if isinstance(s.get('tvdbId'), int)]
            owned.update(row[0] for row in rows)
            with db:
                db.executemany('INSERT OR REPLACE INTO seeds(id,label,libraries) VALUES (?,?,?)', rows)

        def active():
            return self._scan.is_current(generation)

        def count(table):
            return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

        def libraries(gid):
            return {name for row, in db.execute("""
                SELECT DISTINCT s.libraries FROM links l JOIN seeds s ON s.id=l.sid WHERE l.gid=?
            """, (gid,)) for name in json.loads(row)}

        def suffix(names):
            return f' in {", ".join(sorted(names))}' if names else ''

        def failure(label, error):
            if error.authentication_failed:
                raise TvdbScanError(redact_sensitive_text(
                    f'TheTVDB denied the scan. Check the TheTVDB credentials. {label} ({error}).'
                ))
            message = f'{label} ({error})'
            db.execute('INSERT INTO failures VALUES (?,?)', (message, message))

        def remember(sid, meta):
            if meta:
                db.execute('INSERT INTO metadata VALUES (?,?)',
                           (sid, json.dumps({k: v for k, v in meta.items() if k != 'lists'})))

        def phase(name, table, getter):
            self._scan.update(generation, phase=name, total=count(table), processed=0)
            denied = threading.Event()

            def lookup(sid):
                if not active() or denied.is_set():
                    return None
                try:
                    return getter(sid, required=True, checked=True)
                except TvdbScanError as error:
                    if error.authentication_failed:
                        denied.set()
                    return error

            processed = 0
            last = None
            while active():
                # No open cursor or transaction when submitting network work.
                page = db.execute(f'SELECT id FROM {table} WHERE id>? ORDER BY id LIMIT 64',
                                  (last,)).fetchall() if last is not None else db.execute(
                    f'SELECT id FROM {table} ORDER BY id LIMIT 64').fetchall()
                if not page:
                    return
                last = page[-1][0]
                ids = [row[0] for row in page]
                hits = self._scan_hits('lists' if name == 'franchises' else 'series', ids)
                pending = (sid for sid in ids if sid not in hits)
                ready = list(hits.items())
                ready.extend((sid, task.result()) for sid, task in tv_store.completed(pool, lookup, pending, active))
                if not active():
                    return
                with db:
                    for sid, value in ready:
                        processed += 1
                        self._scan.update(generation, processed=processed)
                        yield sid, value

        total = count('seeds')
        verified_empty_list = False
        with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as pool:
            groups = 0
            for sid, meta in phase('shows', 'seeds', self._get_series_extended):
                name, libs = db.execute('SELECT label,libraries FROM seeds WHERE id=?', (sid,)).fetchone()
                if isinstance(meta, TvdbScanError):
                    label = f'owned show "{name}" (series {sid})' if name else f'owned series {sid}'
                    failure(label + suffix(json.loads(libs)), meta)
                    db.execute('UPDATE seeds SET failed=1 WHERE id=?', (sid,))
                    db.execute('INSERT INTO unchecked VALUES (?)', (sid,))
                elif meta:
                    if show_existing:
                        remember(sid, meta)
                    for item in meta.get('lists', []):
                        if item.get('isOfficial'):
                            gid = item['id']
                            groups += db.execute('INSERT OR IGNORE INTO groups_found(id,label) VALUES (?,?)',
                                                 (gid, item.get('name', 'Unknown franchise'))).rowcount
                            db.execute('INSERT OR IGNORE INTO links VALUES (?,?)', (gid, sid))
                self._scan.update(generation, current_show=name, franchises_found=groups)

            position = 0
            for gid, data in phase('franchises', 'groups_found', self._get_list_members):
                label = db.execute('SELECT label FROM groups_found WHERE id=?', (gid,)).fetchone()[0]
                if isinstance(data, TvdbScanError):
                    failure(f'franchise list {gid} "{label}"' + suffix(libraries(gid)), data)
                    db.execute('INSERT OR IGNORE INTO unchecked SELECT sid FROM links WHERE gid=?', (gid,))
                    continue
                if data is None:
                    continue
                ids = data.get('series', [])
                if len(ids) < 2:
                    verified_empty_list = True
                    continue
                position += 1
                db.execute('UPDATE groups_found SET title=?,position=? WHERE id=?',
                           (data.get('name') or label, position, gid))
                for batch in movie_store.batches(ids):
                    if not active():
                        return TvdbFranchiseScanResult()
                    db.executemany('INSERT INTO members VALUES (?,?)', ((gid, sid) for sid in batch))
                db.execute("""
                    INSERT OR IGNORE INTO links SELECT m.gid,m.sid FROM members m
                    JOIN seeds s ON s.id=m.sid WHERE m.gid=? AND s.failed=1
                """, (gid,))
                if not verified_empty_list and all(sid in owned for sid in ids):
                    verified_empty_list = True

            if not active():
                return TvdbFranchiseScanResult()
            db.execute('CREATE TABLE needed(id INTEGER PRIMARY KEY)')
            with db:
                candidates = db.execute("""
                    SELECT DISTINCT sid FROM members WHERE sid NOT IN (SELECT id FROM seeds)
                """)
                db.executemany('INSERT INTO needed VALUES (?)',
                               ((sid,) for sid, in candidates if show_existing or sid not in owned))
            for sid, meta in phase('titles', 'needed', self._get_series_extended):
                if isinstance(meta, TvdbScanError):
                    names = set()
                    labels = []
                    for gid, name in db.execute("""
                        SELECT g.id,g.label FROM members m JOIN groups_found g ON g.id=m.gid
                        WHERE m.sid=? ORDER BY g.position
                    """, (sid,)):
                        names.update(libraries(gid))
                        labels.append(f'"{name}" (list {gid})')
                        db.execute('INSERT OR IGNORE INTO unchecked SELECT sid FROM links WHERE gid=?', (gid,))
                    failure(f'franchise member series {sid} in {", ".join(labels)}' + suffix(names), meta)
                else:
                    remember(sid, meta)

        if not active():
            return TvdbFranchiseScanResult()
        self._save_cache()
        with db:
            for gid, title in db.execute('SELECT id,title FROM groups_found WHERE position IS NOT NULL ORDER BY position'):
                names = sorted(libraries(gid))
                members = db.execute("""
                    SELECT m.sid,t.payload FROM members m JOIN metadata t ON t.id=m.sid
                    WHERE m.gid=? ORDER BY m.rowid
                """, (gid,))
                for page in movie_store.batches(members):
                    if not active():
                        return TvdbFranchiseScanResult()
                    results.add(title, (
                        # Without existing shows only unowned candidates were staged.
                        dict(self._entry(sid, json.loads(payload), title, bool(show_existing) and sid in owned),
                             libraries=names)
                        for sid, payload in page
                    ))
        gaps = results.ordered()
        unchecked = count('unchecked')
        checked = total - unchecked
        failure_count, failures = results.problems()
        if failures and not checked and not verified_empty_list and not any(not gap['owned'] for gap in gaps):
            raise TvdbScanError(redact_sensitive_text(
                f'TheTVDB could not verify any franchises. {"; ".join(failures)}.'
            ))
        warning = gap_scan_warning('shows', checked, unchecked, gaps, failures, problem_count=failure_count)
        return TvdbFranchiseScanResult(
            gaps=gaps, warning=warning, checked_count=checked, unchecked_count=unchecked,
        )

    @staticmethod
    def _entry(sid, meta, franchise_name, is_owned):
        return {
            'tvdbId': sid,
            'name': meta.get('name', 'Unknown'),
            'year': meta.get('year') or 'N/A',
            'releaseDate': meta.get('firstAired') or '',
            'posterUrl': meta.get('image'),
            'overview': meta.get('overview', ''),
            'slug': meta.get('slug'),
            'franchiseName': franchise_name,
            'owned': is_owned,
        }

    @staticmethod
    def _collect_list_gaps(
        lst: dict,
        members: dict,
        owned_series_ids: set[int],
        show_existing: bool,
        lookup_series: Callable[[int], dict | None],
    ) -> list[dict]:
        """Build gap entries for a single franchise list's members."""
        member_ids = members.get('series', [])
        if len(member_ids) < 2:
            return []  # nothing can be "missing" from a single-entry list
        franchise_name = members.get('name') or lst.get('name', 'Unknown franchise')
        out = []
        for sid in member_ids:
            is_owned = sid in owned_series_ids
            if is_owned and not show_existing:
                continue
            meta = lookup_series(sid)
            if not meta:
                continue
            out.append(TvdbService._entry(sid, meta, franchise_name, is_owned))
        return out

    @staticmethod
    def _lists_for_show(meta: dict) -> dict:
        """Offer the most popular custom lists only without an official list."""
        lists = {lst['id']: lst for lst in meta.get('lists', [])}
        has_official = any(lst.get('isOfficial') for lst in lists.values())
        custom = [] if has_official else sorted(
            lists.values(),
            key=lambda lst: (-(lst.get('score') or 0), (lst.get('name') or '').casefold(), lst['id']),
        )[:_CUSTOM_LIST_LIMIT]
        return {
            'hasOfficialList': has_official,
            'customLists': [
                {'id': lst['id'], 'name': lst.get('name') or 'Unnamed list',
                 'url': f"https://thetvdb.com/lists/{lst['id']}"}
                for lst in custom
            ],
        }

    def get_lists_for_show(self, series_id: int) -> tuple[dict | None, str | None]:
        meta = self._get_series_extended(series_id)
        if not meta:
            return None, 'Could not load this show from TheTVDB'
        return self._lists_for_show(meta), None

    def find_gaps_for_show(
        self,
        series_id: int,
        owned_series_ids: set[int],
        show_existing: bool = False,
        list_id: int | None = None,
    ) -> tuple[list[dict] | None, str | None]:
        """Find franchise gaps for a single owned series (click-through lookup)."""
        meta = self._get_series_extended(series_id)
        if not meta:
            return None, 'Could not load this show from TheTVDB'

        if list_id is not None:
            choices = self._lists_for_show(meta)
            if not any(lst['id'] == list_id for lst in choices['customLists']):
                return None, 'Choose one of the available custom lists for this show'
            members = self._get_list_members(list_id)
            if members is None:
                return None, 'Could not load the selected custom list from TheTVDB'
            if series_id not in members.get('series', []):
                return None, 'The selected custom list no longer contains this show'

        gaps: list[dict] = []
        seen_lists: set[int] = set()
        for lst in meta.get('lists', []):
            if list_id is None and not lst.get('isOfficial'):
                continue
            if list_id is not None and lst['id'] != list_id:
                continue
            member_list_id = lst['id']
            if member_list_id in seen_lists:
                continue
            seen_lists.add(member_list_id)
            members = self._get_list_members(member_list_id)
            if members:
                gaps.extend(self._collect_list_gaps(
                    lst, members, owned_series_ids, show_existing, self._get_series_extended,
                ))

        self._save_cache()
        gaps.sort(key=lambda g: (g['franchiseName'], str(g['year'])))
        return gaps, None

    def hydrate_gaps(self, gaps: list[dict]) -> list[dict]:
        """Re-attach display fields (poster/overview/slug/first-aired) to stored
        TV gaps by reading the warm series cache — no network calls. The TV
        analogue of `TmdbService.hydrate_gaps`, used to reopen a saved TV scan in
        the Missing view. A series not in the cache keeps its stored fields.
        """
        out = []
        with self._cache_lock:
            for g in gaps:
                sid = g.get('tvdbId')
                meta = self._cached('series', sid) if sid is not None else None
                if not meta:
                    out.append(g)
                    continue
                first_aired = meta.get('firstAired') or g.get('releaseDate', '')
                out.append({
                    **g,
                    'tvdbId': sid,
                    'name': meta.get('name') or g.get('name', 'Unknown'),
                    'year': meta.get('year') or g.get('year') or 'N/A',
                    'releaseDate': first_aired,
                    'posterUrl': meta.get('image') or g.get('posterUrl'),
                    'overview': meta.get('overview', ''),
                    'slug': meta.get('slug'),
                    'franchiseName': g.get('franchiseName', ''),
                    'owned': bool(g.get('owned', False)),
                })
        return out

    def get_history_posters(self, series_ids: list[int]) -> dict[int, str | None]:
        """Recover posters for legacy history entries after the series cache expires."""
        if not series_ids or not self.is_configured:
            return {}

        def lookup(sid):
            try:
                meta = self._get_series_extended(sid)
                return (sid, meta.get('image')) if meta is not None else None
            except (requests.RequestException, ValueError) as e:
                logger.warning("Failed to recover poster for TVDB %s: %s", sid, e)
                return None

        with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as pool:
            return dict(result for result in pool.map(lookup, series_ids) if result is not None)

    # -- Scan orchestration --

    @property
    def scan_progress(self) -> dict:
        snapshot = self._scan.snapshot
        return self._scan.completed_snapshot if snapshot['status'] == 'done' else snapshot

    @property
    def last_completed_scan(self) -> dict:
        return self._scan.completed_snapshot

    def start_scan(
        self,
        owned_shows: list[dict],
        owned_series_ids: set[int],
        show_existing: bool = False,
        library_names: list[str] | None = None,
    ) -> None:
        libraries = list(library_names or [])
        generation = self._scan.begin(
            total=len(owned_shows),
            total_owned=len(owned_series_ids),
            libraries=libraries,
        )
        thread = threading.Thread(
            target=copy_context().run,
            args=(self._run_scan, owned_shows, owned_series_ids, show_existing, libraries, generation),
            name='gaps-tv-tvdb',
            daemon=True,
        )
        thread.start()

    def cancel_scan(self) -> bool:
        """Stop the running scan. Returns True if a scan was running."""
        return self._scan.cancel()

    def persist_last_scan(
        self, result: TvdbFranchiseScanResult, owned_series_ids: set[int], libraries: list[str], completed_at: str,
        *, tracker: ScanProgressTracker | None = None,
    ) -> movie_store.Rows | None:
        return persist_gap_scan('last_tv_scan_tvdb', {
            'provider': 'tvdb',
            'gaps': result.gaps,
            'total_owned': len(owned_series_ids),
            'libraries': libraries,
            'completed_at': completed_at,
        }, result.warning, legacy_key='last_tv_scan', tracker=tracker)

    def _run_scan(
        self,
        owned_shows: list[dict],
        owned_series_ids: set[int],
        show_existing: bool,
        libraries: list[str],
        generation: int,
    ) -> None:
        try:
            result = self.find_franchise_gaps(owned_shows, owned_series_ids, show_existing, generation)
            completed_at = datetime.now(timezone.utc).isoformat()
            # A newer scan or a cancel superseded us — leave their state alone.
            self._scan.update(generation, scan_warning=result.warning)
            if not self._scan.accept_result(generation):
                return
            scan_history.record(
                media_type='tv',
                libraries=libraries,
                total_owned=len(owned_series_ids),
                missing=0,  # record counts actionable rows during compaction
                status='partial' if result.warning else 'success',
                trigger='manual',
                message=result.warning,
                completed_at=completed_at,
                gaps=result.gaps,
            )
            published = self.persist_last_scan(result, owned_series_ids, libraries, completed_at, tracker=self._scan)
            if isinstance(published, movie_store.Rows):
                result.gaps = published
            self._scan.finish(generation, gaps=result.gaps, total_owned=len(owned_series_ids),
                              completed_at=completed_at)
        except Exception as e:
            if not self._scan.fail(generation, str(e)):
                return
            if isinstance(e, TvdbScanError):
                logger.warning("%s", e)
            else:
                logger.exception("TVDB scan failed")
            scan_history.record(
                media_type='tv',
                libraries=libraries,
                total_owned=len(owned_series_ids),
                missing=0,
                status='error',
                trigger='manual',
                message=str(e),
            )
