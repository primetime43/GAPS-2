import json
import logging
import os
import threading
from collections.abc import Callable
from contextvars import copy_context
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from app.models.language import normalize_language
from app.services import config_store, scan_history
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

        # Persistent caches (mirrors tmdb_service's two-map shape):
        #   _series_cache:  series_id -> {name, year, image, slug, lists:[list base dicts]}
        #   _list_cache:    list_id   -> {name, image, url, series:[member series ids]}
        self._cache_lock = threading.Lock()
        self._series_cache: dict[int, dict] = {}
        self._list_cache: dict[int, dict] = {}
        self._series_ts: dict[int, float] = {}
        self._list_ts: dict[int, float] = {}
        self._cache_file = os.path.join(config_store.data_dir(), _CACHE_FILE_NAME)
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

    def _load_cache(self) -> None:
        if not os.path.isfile(self._cache_file):
            return
        try:
            with open(self._cache_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to load TVDB cache: %s", e)
            return
        if not isinstance(data, dict):
            return
        if data.get('language', 'eng') != self._language:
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
                try:
                    key = int(raw_key)
                except (TypeError, ValueError):
                    continue
                dest[key] = value
                ts_dest[key] = ts
        if self._series_cache or self._list_cache:
            logger.info(
                "Loaded TVDB cache: %d series, %d franchise lists",
                len(self._series_cache), len(self._list_cache),
            )

    def _save_cache(self) -> None:
        now = time.time()
        with self._cache_lock:
            for key in self._series_cache:
                self._series_ts.setdefault(key, now)
            for key in self._list_cache:
                self._list_ts.setdefault(key, now)
            payload = {
                'version': 1,
                'language': self._language,
                'series': {
                    str(k): {'value': v, 'at': self._series_ts.get(k, now)}
                    for k, v in self._series_cache.items()
                },
                'lists': {
                    str(k): {'value': v, 'at': self._list_ts.get(k, now)}
                    for k, v in self._list_cache.items()
                },
            }
        try:
            tmp = self._cache_file + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(payload, f)
            os.replace(tmp, self._cache_file)
        except OSError as e:
            logger.warning("Failed to persist TVDB cache: %s", e)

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

    def _get_series_extended(self, series_id: int, *, required: bool = False) -> dict | None:
        """Fetch a series' extended record (metadata + franchise lists), cached.

        Returns {name, year, image, slug, lists:[list base dicts]}.
        """
        with self._cache_lock:
            cached = self._series_cache.get(series_id)
            # Re-fetch older entries missing release dates or list popularity.
            if (cached is not None and 'firstAired' in cached
                    and all('score' in lst for lst in cached.get('lists', []))):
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
            self._series_cache[series_id] = meta
        return meta

    def _get_list_members(self, list_id: int, *, required: bool = False) -> dict | None:
        """Fetch a franchise list's member series IDs (+ list metadata), cached."""
        with self._cache_lock:
            if list_id in self._list_cache:
                return self._list_cache[list_id]

        data = self._extended_data(f'/lists/{list_id}/extended', 'entities', required=required)
        if data is None:
            return None
        translated = self._translation(f'/lists/{list_id}')
        series_ids = []
        seen_series = set()
        for ent in (data.get('entities') or []):
            sid = ent.get('seriesId')
            if isinstance(sid, int) and sid > 0 and sid not in seen_series:
                seen_series.add(sid)
                series_ids.append(sid)
        info = {
            'name': translated.get('name') or data.get('name', 'Unknown franchise'),
            'image': data.get('image'),
            'url': data.get('url'),
            'series': series_ids,
        }
        with self._cache_lock:
            self._list_cache[list_id] = info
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
        def superseded() -> bool:
            return not self._scan.is_current(generation)

        owned = {show['tvdbId']: show for show in owned_shows if isinstance(show.get('tvdbId'), int)}
        owned_series_ids.update(owned)
        seeds_by_list: dict[int, set[int]] = {}
        libraries_by_list: dict[int, set[str]] = {}
        relevant_lists: list[dict] = []  # list-base dicts, deduped
        series_metadata: dict[int, dict | None] = {}
        unchecked_shows: set[int] = set()
        failures: list[str] = []
        denied = threading.Event()

        def set_phase(phase: str, total: int) -> None:
            self._scan.update(generation, phase=phase, total=total, processed=0)

        def lookup(getter, item_id: int) -> dict | None:
            if denied.is_set() or superseded():
                return None
            try:
                return getter(item_id, required=True)
            except TvdbScanError as error:
                if error.authentication_failed:
                    denied.set()
                raise

        def lookup_result(future, describe_failure: Callable[[], tuple[str, set[int]]]) -> dict | None:
            try:
                return future.result()
            except TvdbScanError as error:
                description, affected = describe_failure()
                if error.authentication_failed:
                    raise TvdbScanError(redact_sensitive_text(
                        f'TheTVDB denied the scan. Check the TheTVDB credentials. {description} ({error}).'
                    )) from None
                unchecked_shows.update(affected)
                failures.append(f'{description} ({error})')
                return None

        def library_suffix(libraries) -> str:
            return f' in {", ".join(sorted(libraries))}' if libraries else ''

        # Phase 1: fetch each owned show's extended record (which carries its
        # franchise lists) in parallel. Each phase has its own count, so the
        # denominator stays meaningful instead of growing as work is discovered.
        set_phase('shows', len(owned))
        processed = 0
        with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as ex:
            futures = {ex.submit(lookup, self._get_series_extended, sid): sid for sid in owned}
            for fut in as_completed(futures):
                if superseded():
                    return TvdbFranchiseScanResult()
                processed += 1
                sid = futures[fut]
                name = owned[sid].get('name') or ''
                libraries = owned[sid].get('libraries') or []
                label = f'owned show "{name}" (series {sid})' if name else f'owned series {sid}'
                meta = lookup_result(fut, lambda: (label + library_suffix(libraries), {sid}))
                series_metadata[sid] = meta
                self._scan.update(generation, processed=processed,
                                  current_show=name)
                if not meta:
                    continue
                for lst in meta.get('lists', []):
                    if not lst.get('isOfficial'):
                        continue
                    list_id = lst.get('id')
                    if list_id not in libraries_by_list:
                        libraries_by_list[list_id] = set()
                        relevant_lists.append(lst)
                    libraries_by_list[list_id].update(libraries)
                    seeds_by_list.setdefault(list_id, set()).add(sid)
                self._scan.update(generation, franchises_found=len(relevant_lists))

        if superseded():
            return TvdbFranchiseScanResult()

        # Phase 2: fetch each relevant franchise's member list in parallel.
        set_phase('franchises', len(relevant_lists))
        processed = 0
        members_by_list: list[tuple[dict, dict]] = []
        verified_empty_list = False
        with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as ex:
            futures = {
                ex.submit(lookup, self._get_list_members, lst['id']): lst for lst in relevant_lists
            }
            for fut in as_completed(futures):
                if superseded():
                    return TvdbFranchiseScanResult()
                processed += 1
                lst = futures[fut]
                list_id = lst['id']
                label = f'franchise list {list_id} "{lst["name"]}"' + library_suffix(libraries_by_list[list_id])
                members = lookup_result(fut, lambda: (label, seeds_by_list[list_id]))
                self._scan.update(generation, processed=processed)
                if members is None:
                    continue
                if len(members.get('series', [])) >= 2:
                    # A verified list can establish membership for an owned
                    # show whose own metadata did not load.
                    for sid in members['series']:
                        if sid in owned and series_metadata[sid] is None:
                            seeds_by_list[list_id].add(sid)
                            libraries_by_list[list_id].update(owned[sid].get('libraries') or [])
                    members_by_list.append((lst, members))
                else:
                    verified_empty_list = True

        # Determine which member series still need metadata (cached ones are free).
        needed: dict[int, list[dict]] = {}
        for lst, members in members_by_list:
            for sid in members.get('series', []):
                if sid in owned_series_ids and not show_existing:
                    continue
                if sid not in series_metadata:
                    needed.setdefault(sid, []).append(lst)

        def describe_member(sid: int) -> tuple[str, set[int]]:
            lists = needed[sid]
            affected = set().union(*(seeds_by_list[lst['id']] for lst in lists))
            libraries = set().union(*(libraries_by_list[lst['id']] for lst in lists))
            franchises = ', '.join(f'"{lst["name"]}" (list {lst["id"]})' for lst in lists)
            return f'franchise member series {sid} in {franchises}' + library_suffix(libraries), affected

        # Phase 3: prefetch member metadata in parallel.
        set_phase('titles', len(needed))
        processed = 0
        with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as ex:
            futures = {ex.submit(lookup, self._get_series_extended, sid): sid for sid in needed}
            for fut in as_completed(futures):
                if superseded():
                    return TvdbFranchiseScanResult()
                processed += 1
                sid = futures[fut]
                series_metadata[sid] = lookup_result(fut, lambda: describe_member(sid))
                self._scan.update(generation, processed=processed)

        if superseded():
            return TvdbFranchiseScanResult()
        self._save_cache()

        # Build gaps from the records verified by this scan.
        gaps: list[dict] = []
        for lst, members in members_by_list:
            if owned_series_ids.issuperset(members['series']):
                verified_empty_list = True
            libraries = sorted(libraries_by_list[lst['id']])
            for gap in self._collect_list_gaps(lst, members, owned_series_ids, show_existing, series_metadata.get):
                gap['libraries'] = libraries
                gaps.append(gap)

        gaps.sort(key=lambda g: (g['franchiseName'], str(g['year'])))
        checked = len(owned) - len(unchecked_shows)
        failures.sort()
        if failures and not checked and not verified_empty_list and not any(not gap['owned'] for gap in gaps):
            raise TvdbScanError(redact_sensitive_text(
                f'TheTVDB could not verify any franchises. {"; ".join(failures[:5])}.'
            ))
        warning = gap_scan_warning('shows', checked, len(unchecked_shows), gaps, failures)
        return TvdbFranchiseScanResult(
            gaps=gaps, warning=warning, checked_count=checked, unchecked_count=len(unchecked_shows),
        )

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
            out.append({
                'tvdbId': sid,
                'name': meta.get('name', 'Unknown'),
                'year': meta.get('year') or 'N/A',
                'releaseDate': meta.get('firstAired') or '',
                'posterUrl': meta.get('image'),
                'overview': meta.get('overview', ''),
                'slug': meta.get('slug'),
                'franchiseName': franchise_name,
                'owned': is_owned,
            })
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
                meta = self._series_cache.get(sid) if sid is not None else None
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
            args=(self._run_scan, list(owned_shows), set(owned_series_ids), show_existing, libraries, generation),
            daemon=True,
        )
        thread.start()

    def cancel_scan(self) -> bool:
        """Stop the running scan. Returns True if a scan was running."""
        return self._scan.cancel()

    def persist_last_scan(
        self, result: TvdbFranchiseScanResult, owned_series_ids: set[int], libraries: list[str], completed_at: str,
    ) -> None:
        persist_gap_scan('last_tv_scan_tvdb', {
            'provider': 'tvdb',
            'gaps': result.gaps,
            'total_owned': len(owned_series_ids),
            'libraries': libraries,
            'completed_at': completed_at,
        }, result.warning, legacy_key='last_tv_scan')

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
            if not self._scan.finish(generation, gaps=result.gaps,
                                     total_owned=len(owned_series_ids), completed_at=completed_at):
                return
            self.persist_last_scan(result, owned_series_ids, libraries, completed_at)
            missing_gaps = [g for g in result.gaps if not g.get('owned')]
            scan_history.record(
                media_type='tv',
                libraries=libraries,
                total_owned=len(owned_series_ids),
                missing=len(missing_gaps),
                status='partial' if result.warning else 'success',
                trigger='manual',
                message=result.warning,
                completed_at=completed_at,
                gaps=missing_gaps,
            )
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
