import json
import logging
import os
import re
import threading
from contextvars import copy_context
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
import requests

from app.models.language import normalize_language
from app.services import config_store, scan_history
from app.services.redaction import redact_sensitive_text
from app.services.scan_progress import ScanProgressTracker

logger = logging.getLogger(__name__)

_CACHE_FILE_NAME = 'tmdb_cache.json'
_COLLECTION_CACHE_VERSION = 2
# External-id maps live in their own file so an actor lookup (which resolves a few
# new ids) doesn't rewrite the much larger collection cache every time.
_ID_CACHE_FILE_NAME = 'tmdb_external_ids.json'

# Heuristics for decluttering an actor's filmography (issue #49): TMDB's
# movie_credits cast list mixes real acting roles with DVD extras, featurettes,
# "making-of" docs, and "as themselves" tribute/talk-show appearances. These
# signals flag the latter so they're hidden by default (revealable via a toggle).
_DOCUMENTARY_GENRE_ID = 99
# Genres that signal non-acting filler in a filmography: documentary (99) plus
# the TV-only talk (10767), news (10763), and reality (10764) genres, which are
# almost always "as themselves" appearances rather than roles.
_MINOR_GENRE_IDS = {99, 10767, 10763, 10764}
_MINOR_VOTE_THRESHOLD = 10
# Word-boundary match so "Self/Himself/Herself" credits are caught without
# nuking real characters that merely contain the letters (e.g. "Selfridge").
_SELF_APPEARANCE_RE = re.compile(r"\b(self|himself|herself|themselves)\b", re.IGNORECASE)
# Collection memberships rarely change but new movies can be added to existing
# collections (sequels, reissues), so re-fetch weekly to balance freshness vs.
# TMDB rate limits.
_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
# External-id maps (TMDB->IMDb, TMDB->TheTVDB) are effectively immutable, so they
# get a much longer TTL — the whole point is to resolve each title from TMDB once
# and never pay that per-movie /external_ids call again. The long expiry is just a
# self-heal backstop for the rare bad entry.
_ID_CACHE_TTL_SECONDS = 365 * 24 * 60 * 60
# Concurrency for batch /external_ids resolution. TMDB tolerates ~50 req/s, so
# this stays well under the limit while cutting wall-clock on a cold (uncached)
# filmography. Single source of truth — callers use the batch helpers below.
_EXTERNAL_ID_WORKERS = 16
# Popular titles (and their lead casts) only shift over days as new releases
# trend, so cache the derived suggestions for a day. In-memory only, so a restart
# refetches regardless.
_POPULAR_CACHE_TTL_SECONDS = 24 * 60 * 60
_METADATA_RETRY_WAIT_LIMIT = 10
_SCAN_SNAPSHOT_WRITE_LOCK = threading.Lock()


class TmdbMetadataError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class TmdbMovieLookupError(TmdbMetadataError):
    """TMDB could not provide a usable answer for a movie collection scan."""


class TmdbEpisodeMetadataError(TmdbMetadataError):
    """TMDB could not provide a show or season for an episode scan."""


@dataclass
class TmdbGapScanResult:
    gaps: list[dict] = field(default_factory=list)
    warning: str = ''
    checked_count: int = 0
    unchecked_count: int = 0
    error: str = ''


class TmdbService:
    def __init__(self, base_url: str, image_base_url: str):
        self._base_url = base_url
        self._image_base_url = image_base_url
        # Shared HTTP session: connection pooling + keep-alive so the hundreds of
        # TMDB calls during a scan reuse connections instead of paying a fresh
        # TLS handshake each time. pool_maxsize matches the worker count so
        # concurrent workers don't exhaust the pool (which would churn connections).
        self._session = requests.Session()
        _adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=_EXTERNAL_ID_WORKERS)
        self._session.mount('https://', _adapter)  # TMDB is HTTPS-only
        self._metadata_rate_limit_lock = threading.Lock()
        self._metadata_retry_at = 0.0
        self._api_key: str | None = config_store.get('tmdb_api_key')
        # Preference-derived scan settings (language + quality filter). Loaded
        # here and refreshed via reload_preferences() when the user saves.
        self._language: str = 'en'
        self._quality_filter_enabled: bool = False
        self._min_rating: float = 0.0
        self._min_vote_count: int = 0
        self._apply_preferences()

        # In-memory caches to avoid redundant TMDB API calls
        self._id_cache: dict[str, int | None] = {}
        self._movie_collection_cache: dict[int, int | None] = {}
        self._collection_cache: dict[int, dict] = {}
        # Actor filmography lookups (issue #49). Not persisted — credits change as
        # actors make new films, and these are cheap single calls to regenerate.
        self._person_credits_cache: dict[int, dict] = {}
        # Movie -> IMDb ID lookups for external links / IMDb ratings. Persisted
        # (see _save_id_cache): IMDb IDs are stable, and resolving them is one TMDB
        # /external_ids call *per movie*, so the Actors filmography view would
        # otherwise re-pay dozens of calls every session. Cache once, keep. A
        # cached None (TMDB has no IMDb id) is kept in memory but NOT persisted, so
        # a title that gains an id later is re-checked after a restart.
        self._imdb_id_cache: dict[int, str | None] = {}
        # TMDB TV id -> {tvdbId, imdbId}, for actor TV gaps (Sonarr / ignore /
        # IMDb ratings). Persisted like _imdb_id_cache; a fully-empty result
        # ({tvdbId: None, imdbId: None}) is a negative and not persisted.
        self._tv_external_cache: dict[int, dict] = {}
        # Movie/TV genre lists, cached separately per language on demand.
        self._genre_cache: dict[tuple[str, str], list[dict]] = {}
        # Suggested actors for the empty-search grid, keyed by media type
        # ('movie'/'tv') -> {'people': [...], 'at': float}. Cached briefly
        # (see _POPULAR_CACHE_TTL_SECONDS). In-memory only.
        self._popular_people_cache: dict[str, dict] = {}

        # Persistent cache for the collection lookups (the expensive ones).
        # _id_cache is intentionally not persisted — its search-key entries are
        # cheap to regenerate and least stable. Per-entry timestamps live in
        # parallel dicts so the in-memory cache shape stays unchanged.
        self._mc_cache_ts: dict[int, float] = {}
        self._coll_cache_ts: dict[int, float] = {}
        self._imdb_id_cache_ts: dict[int, float] = {}
        self._tv_external_cache_ts: dict[int, float] = {}
        # Set when an id map gains a new entry; persist_caches() skips the disk
        # write entirely when nothing changed (e.g. an all-cache-hit lookup).
        self._id_cache_dirty = False
        self._cache_file = os.path.join(config_store.data_dir(), _CACHE_FILE_NAME)
        self._id_cache_file = os.path.join(config_store.data_dir(), _ID_CACHE_FILE_NAME)
        # _cache_lock protects in-memory dict reads/writes (held briefly).
        # _cache_save_lock protects the file I/O on persist (held while writing
        # the temp file). Separate so HTTP-driven dict updates don't block on
        # the multi-MB JSON write to disk.
        self._cache_lock = threading.Lock()
        self._cache_save_lock = threading.Lock()
        self._load_persistent_cache()

        # Scan progress tracking (shared between request thread and scan thread).
        # Seeded from the last persisted scan so the "Last Scan" card and gaps
        # list survive a backend restart.
        self._scan = ScanProgressTracker(
            extra_fields={
                'current_movie': '', 'collections_found': 0, 'rating_filter_complete': False, 'scan_warning': '',
            },
            seed_key='last_scan',
        )
        self._tv_scan = ScanProgressTracker(
            extra_fields={'phase': 'shows', 'current_show': '', 'franchises_found': 0, 'scan_warning': ''},
            seed_key='last_tv_scan_tmdb',
            seed_provider='tmdb',
        )

    @property
    def api_key(self) -> str | None:
        return self._api_key

    def reload_preferences(self) -> None:
        """Reload preference-derived scan settings from the config store."""
        previous_language = self._language
        self._apply_preferences()
        if self._language == previous_language:
            return
        with self._cache_lock:
            self._id_cache.clear()
            self._movie_collection_cache.clear()
            self._collection_cache.clear()
            self._mc_cache_ts.clear()
            self._coll_cache_ts.clear()
            self._person_credits_cache.clear()
            self._popular_people_cache.clear()
            self._genre_cache.clear()
        try:
            os.remove(self._cache_file)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Failed to remove localized TMDB cache %s: %s", self._cache_file, e)

    def _apply_preferences(self) -> None:
        prefs = config_store.get('preferences', {})
        self._language = normalize_language(prefs.get('language'))
        self._quality_filter_enabled = bool(prefs.get('qualityFilterEnabled', False))
        try:
            self._min_rating = float(prefs.get('minRating', 0) or 0)
        except (TypeError, ValueError):
            self._min_rating = 0.0
        try:
            self._min_vote_count = int(prefs.get('minVoteCount', 0) or 0)
        except (TypeError, ValueError):
            self._min_vote_count = 0

    @staticmethod
    def _is_released(release_date: str) -> bool:
        """True if the movie has a release date on or before today.

        The quality filter only applies to released titles — unreleased
        movies have no meaningful vote_average/vote_count yet, and filtering
        them here would duplicate (and fight with) the future-release toggle.
        """
        if not release_date or len(release_date) < 10:
            return False
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        return release_date[:10] <= today

    def _passes_quality_filter(self, part: dict) -> bool:
        """Whether a missing movie clears the configured rating/vote thresholds."""
        if not self._quality_filter_enabled:
            return True
        if not self._is_released(part.get("release_date") or ""):
            return True
        vote_average = part.get("vote_average") or 0
        vote_count = part.get("vote_count") or 0
        if self._min_rating and vote_average < self._min_rating:
            return False
        if self._min_vote_count and vote_count < self._min_vote_count:
            return False
        return True

    def notification_gaps(self, gaps: list[dict]) -> list[dict]:
        """Apply notification thresholds without discarding stored scan results."""
        return [g for g in gaps if self._passes_quality_filter({
            'release_date': g.get('releaseDate'),
            'vote_average': g.get('voteAverage'),
            'vote_count': g.get('voteCount'),
        })]

    def clear_cache(self) -> None:
        """Clear all TMDB response caches for a fresh scan."""
        with self._cache_lock:
            self._id_cache.clear()
            self._movie_collection_cache.clear()
            self._collection_cache.clear()
            self._imdb_id_cache.clear()
            self._tv_external_cache.clear()
            self._mc_cache_ts.clear()
            self._coll_cache_ts.clear()
            self._imdb_id_cache_ts.clear()
            self._tv_external_cache_ts.clear()
            self._id_cache_dirty = False
        for path in (self._cache_file, self._id_cache_file):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("Failed to remove TMDB cache file %s: %s", path, e)

    @staticmethod
    def _read_cache_json(path: str) -> dict | None:
        """Read a JSON cache file, returning the dict or None on absence/error."""
        if not os.path.isfile(path):
            return None
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to load cache from %s: %s", path, e)
            return None
        return data if isinstance(data, dict) else None

    def _atomic_write_json(self, path: str, payload: dict) -> None:
        """Write payload to path via temp-file + atomic rename (UTF-8)."""
        with self._cache_save_lock:
            try:
                tmp = path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(payload, f)
                os.replace(tmp, path)
            except OSError as e:
                logger.warning("Failed to persist cache %s: %s", path, e)

    def _load_persistent_cache(self) -> None:
        """Populate in-memory caches from disk, dropping entries older than the TTL.

        Collections live in `_cache_file`; the external-id maps live in their own
        `_id_cache_file`. For installs that predate the split, the id maps may
        still be embedded in the collection file — read them from there as a
        one-time migration when the dedicated file isn't present yet.
        """
        collection_data = self._read_cache_json(self._cache_file)
        if collection_data and collection_data.get('language', 'en') == self._language:
            self._load_collection_sections(collection_data)

        id_data = self._read_cache_json(self._id_cache_file)
        if id_data is None:
            id_data = collection_data  # migrate from the legacy combined file
        if id_data:
            self._load_id_sections(id_data)

        if self._movie_collection_cache or self._collection_cache:
            logger.info(
                "Loaded TMDB cache: %d collection memberships, %d collections, "
                "%d imdb ids, %d tv external ids",
                len(self._movie_collection_cache),
                len(self._collection_cache),
                len(self._imdb_id_cache),
                len(self._tv_external_cache),
            )

    def _load_collection_sections(self, data: dict) -> None:
        now = time.time()
        verified_absences = data.get('version') == _COLLECTION_CACHE_VERSION
        for raw_key, entry in (data.get('movie_collection') or {}).items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get('at')
            if not isinstance(ts, (int, float)) or now - ts > _CACHE_TTL_SECONDS:
                continue
            try:
                key = int(raw_key)
            except (TypeError, ValueError):
                continue
            if 'value' not in entry:
                continue
            value = entry['value']
            # Earlier versions also cached failed requests as None.
            if not (type(value) is int or (value is None and verified_absences)):
                continue
            self._movie_collection_cache[key] = value
            self._mc_cache_ts[key] = ts

        for raw_key, entry in (data.get('collections') or {}).items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get('at')
            if not isinstance(ts, (int, float)) or now - ts > _CACHE_TTL_SECONDS:
                continue
            try:
                key = int(raw_key)
            except (TypeError, ValueError):
                continue
            value = entry.get('value')
            if not isinstance(value, dict) or not isinstance(value.get('parts'), list):
                continue
            self._collection_cache[key] = value
            self._coll_cache_ts[key] = ts

    def _load_id_sections(self, data: dict) -> None:
        now = time.time()
        for raw_key, entry in (data.get('imdb_ids') or {}).items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get('at')
            if not isinstance(ts, (int, float)) or now - ts > _ID_CACHE_TTL_SECONDS:
                continue
            try:
                key = int(raw_key)
            except (TypeError, ValueError):
                continue
            value = entry.get('value')
            if value is not None and not isinstance(value, str):
                continue
            self._imdb_id_cache[key] = value
            self._imdb_id_cache_ts[key] = ts

        for raw_key, entry in (data.get('tv_external') or {}).items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get('at')
            if not isinstance(ts, (int, float)) or now - ts > _ID_CACHE_TTL_SECONDS:
                continue
            try:
                key = int(raw_key)
            except (TypeError, ValueError):
                continue
            value = entry.get('value')
            if not isinstance(value, dict):
                continue
            self._tv_external_cache[key] = {
                'tvdbId': value.get('tvdbId'),
                'imdbId': value.get('imdbId'),
            }
            self._tv_external_cache_ts[key] = ts

    def _save_collection_cache(self) -> None:
        """Write the collection caches (the large maps) to `_cache_file`. Called
        at scan end, so the big write is infrequent."""
        now = time.time()
        # Snapshot under the cache lock so concurrent inserts can't corrupt the
        # iteration; serialization + file I/O happen outside it.
        with self._cache_lock:
            for key in self._movie_collection_cache:
                self._mc_cache_ts.setdefault(key, now)
            for key in self._collection_cache:
                self._coll_cache_ts.setdefault(key, now)
            mc_snapshot = list(self._movie_collection_cache.items())
            coll_snapshot = list(self._collection_cache.items())
            mc_ts = dict(self._mc_cache_ts)
            coll_ts = dict(self._coll_cache_ts)

        payload: dict = {
            'version': _COLLECTION_CACHE_VERSION,
            'language': self._language,
            'movie_collection': {
                str(key): {'value': value, 'at': mc_ts.get(key, now)}
                for key, value in mc_snapshot
            },
            'collections': {
                str(key): {'value': value, 'at': coll_ts.get(key, now)}
                for key, value in coll_snapshot
            },
        }
        self._atomic_write_json(self._cache_file, payload)

    def _save_id_cache(self) -> None:
        """Write the external-id maps to their own (small) file. Only *positive*
        resolutions are persisted: a cached None / fully-empty result is a
        negative kept in memory for the session but not on disk, so a title that
        gains an id later is re-checked after a restart instead of staying stale.
        """
        now = time.time()
        with self._cache_lock:
            for key in self._imdb_id_cache:
                self._imdb_id_cache_ts.setdefault(key, now)
            for key in self._tv_external_cache:
                self._tv_external_cache_ts.setdefault(key, now)
            imdb_snapshot = list(self._imdb_id_cache.items())
            tv_snapshot = list(self._tv_external_cache.items())
            imdb_ts = dict(self._imdb_id_cache_ts)
            tv_ts = dict(self._tv_external_cache_ts)

        payload: dict = {
            'version': 1,
            'imdb_ids': {
                str(key): {'value': value, 'at': imdb_ts.get(key, now)}
                for key, value in imdb_snapshot if value is not None
            },
            'tv_external': {
                str(key): {'value': value, 'at': tv_ts.get(key, now)}
                for key, value in tv_snapshot
                if value and (value.get('tvdbId') is not None or value.get('imdbId') is not None)
            },
        }
        self._atomic_write_json(self._id_cache_file, payload)

    def persist_caches(self) -> None:
        """Flush newly-resolved id maps to disk; no-op when nothing changed.

        Called by the Actors / IMDb-ratings endpoints after a batch of per-title
        /external_ids lookups so each resolved id survives a restart. Writes only
        the small id-cache file (not the collection cache). Clearing the dirty
        flag *before* the write means a concurrent insert that misses this
        snapshot re-arms it and is captured by the next call.
        """
        with self._cache_lock:
            if not self._id_cache_dirty:
                return
            self._id_cache_dirty = False
        self._save_id_cache()

    def test_api_key(self, api_key: str) -> tuple[bool, int]:
        url = f"{self._base_url}/configuration?api_key={api_key}"
        response = self._session.get(url, timeout=10)
        return response.status_code == 200, response.status_code

    def save_api_key(self, api_key: str) -> tuple[bool, int]:
        valid, status_code = self.test_api_key(api_key)
        if valid:
            self._api_key = api_key
            config_store.put('tmdb_api_key', api_key)
        return valid, status_code

    def clear_api_key(self) -> None:
        config_store.remove('tmdb_api_key')
        self._api_key = None

    def _movie_lookup(self, api_key: str, path: str, **params) -> dict:
        """Read TMDB metadata without turning an upstream error into an empty result."""
        try:
            return self._request_scan_metadata(path, {'api_key': api_key, **params})
        except TmdbMetadataError as error:
            raise TmdbMovieLookupError(str(error), error.status) from None

    def resolve_tmdb_id(
        self,
        api_key: str,
        tmdb_id: int | None,
        imdb_id: str | None,
        title: str | None,
        year: int | None,
    ) -> int | None:
        """Resolve a TMDB ID using fallback chain: TMDB ID -> IMDB /find -> title+year search."""
        # 1. Already have a TMDB ID
        if tmdb_id:
            return tmdb_id

        # 2. Try IMDB ID via /find endpoint (cached)
        if imdb_id:
            cache_key = f"imdb:{imdb_id}"
            with self._cache_lock:
                cached = cache_key in self._id_cache
                resolved = self._id_cache.get(cache_key)
            if not cached:
                data = self._movie_lookup(api_key, f'/find/{imdb_id}', external_source='imdb_id')
                results = data.get('movie_results')
                if not isinstance(results, list) or (results and (
                    not isinstance(results[0], dict) or type(results[0].get('id')) is not int
                )):
                    raise TmdbMovieLookupError('TMDB returned invalid IMDb lookup results.')
                resolved = results[0]['id'] if results else None
                with self._cache_lock:
                    self._id_cache[cache_key] = resolved
            if resolved is not None:
                return resolved

        # 3. Try title + year search (cached)
        if title:
            cache_key = f"search:{title.lower()}|{year}"
            with self._cache_lock:
                if cache_key in self._id_cache:
                    return self._id_cache[cache_key]
            params = {'query': title, 'language': self._language}
            if year:
                params['year'] = year
            results = self._movie_lookup(api_key, '/search/movie', **params).get('results')
            if not isinstance(results, list) or any(
                not isinstance(result, dict) or type(result.get('id')) is not int
                or not isinstance(result.get('release_date') or '', str)
                or not isinstance(result.get('title') or '', str)
                for result in results
            ):
                raise TmdbMovieLookupError('TMDB returned invalid movie search results.')
            resolved = results[0]['id'] if results else None
            for result in results:
                result_year = (result.get('release_date') or '')[:4]
                if (result.get('title') or '').lower() == title.lower() and result_year == str(year):
                    resolved = result['id']
                    break
            with self._cache_lock:
                self._id_cache[cache_key] = resolved
            return resolved

        return None

    def _fetch_external_ids(self, media_type: str, tmdb_id: int) -> dict | None:
        """Single TMDB `/{movie|tv}/{id}/external_ids` call, shared by the movie
        and TV resolvers. Returns the parsed JSON, or None on any failure or
        non-200 — callers must treat None as "don't cache" so a transient error
        (e.g. a 429) never poisons the persisted cache with a wrong answer.
        """
        if not self._api_key:
            return None
        try:
            resp = self._session.get(
                f"{self._base_url}/{media_type}/{tmdb_id}/external_ids",
                params={"api_key": self._api_key},
                timeout=10,
            )
            if resp.status_code != 200:
                return None
            return resp.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning("Failed to fetch external ids for %s %s: %s", media_type, tmdb_id, e)
            return None

    def _resolve_external_batch(self, resolver, ids: list) -> list:
        """Run a single-id external-id resolver over a batch concurrently, then
        flush any newly-resolved ids to disk. The shared entry point for the
        Actors / IMDb-ratings endpoints so the worker cap and the persist call
        live here once instead of in each blueprint.
        """
        if not ids:
            return []
        with ThreadPoolExecutor(max_workers=_EXTERNAL_ID_WORKERS) as pool:
            results = list(pool.map(resolver, ids))
        self.persist_caches()
        return results

    def get_imdb_id(self, tmdb_id: int) -> str | None:
        """Resolve a TMDB movie ID to its IMDb ID (e.g. 'tt0133093'), cached.

        Backs the external-link toggle and IMDb ratings: TMDB's list/credit/
        collection responses don't carry IMDb IDs, so we look them up lazily per
        movie. Cached and persisted (see _save_id_cache) — IMDb IDs are
        stable, so each movie is resolved from TMDB once and reused thereafter.
        """
        if not tmdb_id:
            return None
        with self._cache_lock:
            if tmdb_id in self._imdb_id_cache:
                return self._imdb_id_cache[tmdb_id]
        data = self._fetch_external_ids("movie", tmdb_id)
        if data is None:
            return None
        imdb_id = data.get("imdb_id") or None
        with self._cache_lock:
            self._imdb_id_cache[tmdb_id] = imdb_id
            self._imdb_id_cache_ts[tmdb_id] = time.time()
            self._id_cache_dirty = True
        return imdb_id

    def get_imdb_ids(self, tmdb_ids: list[int]) -> list[str | None]:
        """Resolve a batch of TMDB movie IDs to IMDb IDs concurrently (order
        preserved), persisting any newly-resolved ids. Used by /api/imdb/ratings.
        """
        return self._resolve_external_batch(self.get_imdb_id, tmdb_ids)

    def _get_collection_id(self, api_key: str, tmdb_id: int) -> int | None:
        """Get the collection ID for a movie, using cache."""
        with self._cache_lock:
            if tmdb_id in self._movie_collection_cache:
                return self._movie_collection_cache[tmdb_id]

        data = self._movie_lookup(api_key, f'/movie/{tmdb_id}', language=self._language)
        collection = data.get('belongs_to_collection')
        if 'belongs_to_collection' not in data or (collection is not None and (
            not isinstance(collection, dict) or type(collection.get('id')) is not int or collection['id'] <= 0
        )):
            raise TmdbMovieLookupError('TMDB returned invalid movie collection membership.')
        coll_id = collection['id'] if collection else None

        with self._cache_lock:
            self._movie_collection_cache[tmdb_id] = coll_id
        return coll_id

    def _get_collection(self, api_key: str, collection_id: int) -> dict:
        """Fetch full collection data, using cache."""
        with self._cache_lock:
            if collection_id in self._collection_cache:
                return self._collection_cache[collection_id]

        data = self._movie_lookup(api_key, f'/collection/{collection_id}', language=self._language)
        parts = data.get('parts')
        if not isinstance(data.get('name', ''), str) or not isinstance(parts, list) or any(
            not isinstance(part, dict) or type(part.get('id')) is not int
            or not isinstance(part.get('title') or '', str)
            or not isinstance(part.get('release_date') or '', str)
            for part in parts
        ):
            raise TmdbMovieLookupError('TMDB returned invalid collection details.')

        with self._cache_lock:
            self._collection_cache[collection_id] = data
        return data

    def _build_gap_entries(
        self,
        coll_data: dict,
        owned_tmdb_ids: set[int],
        show_existing: bool,
        owned_title_year: set[str] | None = None,
        libraries: set[str] | None = None,
    ) -> list[dict]:
        """Build gap entry dicts from collection data.

        `owned_title_year` (a set of normalized `title|year` keys) is an optional
        fallback so an owned movie that lacks a TMDB id still counts as owned.
        It also covers legacy library entries skipped in an incremental scan.
        """
        collection_name = coll_data.get("name", "Unknown Collection")
        entries = []
        for part in coll_data.get("parts", []):
            part_id = part["id"]
            is_owned = part_id in owned_tmdb_ids
            if not is_owned and owned_title_year:
                part_title = (part.get("title") or "").strip().lower()
                part_release = part.get("release_date") or ""
                part_year = part_release[:4] if part_release else ""
                if f"{part_title}|{part_year}" in owned_title_year:
                    is_owned = True
            if not show_existing and is_owned:
                continue
            # Retain every title: rating/vote thresholds are reversible view
            # filters. Scheduled notifications apply their thresholds separately.
            poster = part.get("poster_path")
            release_date = part.get("release_date") or ""
            if not is_owned and (not release_date or release_date > date.today().isoformat()):
                continue
            entries.append({
                "tmdbId": part_id,
                "name": part.get("title", "Unknown"),
                "year": release_date[:4] if release_date else "N/A",
                "releaseDate": release_date,
                "posterUrl": f"{self._image_base_url}{poster}" if poster else None,
                "overview": part.get("overview", ""),
                "collectionName": collection_name,
                "libraries": sorted(libraries or []),
                "owned": is_owned,
                "voteAverage": part.get("vote_average") or 0,
                "voteCount": part.get("vote_count") or 0,
                "genreIds": part.get("genre_ids") or [],
                "popularity": part.get("popularity") or 0,
            })
        return entries

    def _cached_parts_by_id(self) -> dict[int, dict]:
        """A {movie_id: part} index over every cached collection's `parts`.

        A gap is a *missing* movie (a collection member the user doesn't own), so
        its id is never a key in `_movie_collection_cache` (that maps *owned*
        movies to their collection) — but it does appear in its collection's
        `parts` list, poster and all. So hydration indexes the parts, not the
        owned-membership map. Caller holds `_cache_lock`."""
        parts: dict[int, dict] = {}
        for coll in self._collection_cache.values():
            for part in coll.get("parts", []):
                pid = part.get("id")
                if pid is not None:
                    parts.setdefault(pid, part)
        return parts

    def hydrate_gaps(self, gaps: list[dict]) -> list[dict]:
        """Re-attach display fields (poster, ratings, genres, release date) to a
        list of stored/stripped movie gaps by reading the warm collection cache —
        the same data a live scan builds, with no network calls. Used to reopen a
        saved scan (scan history) in the Missing view. Cache misses keep their
        stored fields, including poster URLs. The history route recovers posters
        for legacy entries that predate persisted URLs.
        """
        out = []
        with self._cache_lock:
            parts_by_id = self._cached_parts_by_id()
            for g in gaps:
                tmdb_id = g.get("tmdbId")
                part = parts_by_id.get(tmdb_id) if tmdb_id is not None else None
                if not part:
                    out.append(g)
                    continue
                poster = part.get("poster_path")
                release_date = part.get("release_date") or ""
                out.append({
                    "tmdbId": tmdb_id,
                    "name": part.get("title") or g.get("name", "Unknown"),
                    "year": release_date[:4] if release_date else g.get("year", "N/A"),
                    "releaseDate": release_date,
                    "posterUrl": f"{self._image_base_url}{poster}" if poster else g.get("posterUrl"),
                    "overview": part.get("overview", ""),
                    "collectionName": g.get("collectionName", ""),
                    "owned": bool(g.get("owned", False)),
                    "voteAverage": part.get("vote_average") or 0,
                    "voteCount": part.get("vote_count") or 0,
                    "genreIds": part.get("genre_ids") or [],
                    "popularity": part.get("popularity") or 0,
                })
        return out

    def get_history_posters(self, movie_ids: list[int]) -> dict[int, str | None]:
        """Recover posters for legacy history entries after the collection cache expires."""
        if not movie_ids or not self._api_key:
            return {}

        def lookup(mid):
            try:
                resp = self._session.get(
                    f"{self._base_url}/movie/{mid}",
                    params={"api_key": self._api_key, "language": self._language},
                    timeout=10,
                )
                if resp.status_code != 200:
                    return None
                poster = resp.json().get('poster_path')
                return mid, f"{self._image_base_url}{poster}" if poster else None
            except (requests.RequestException, ValueError) as e:
                logger.warning("Failed to recover poster for TMDB %s: %s", mid, e)
                return None

        with ThreadPoolExecutor(max_workers=_EXTERNAL_ID_WORKERS) as pool:
            return dict(result for result in pool.map(lookup, movie_ids) if result is not None)

    @property
    def scan_progress(self) -> dict:
        snapshot = self._scan.snapshot
        return self._scan.completed_snapshot if snapshot['status'] == 'done' else snapshot

    @property
    def last_completed_scan(self) -> dict:
        return self._scan.completed_snapshot

    @staticmethod
    def _movie_key(movie: dict) -> str:
        """Stable identity for an owned movie, used to diff the library between
        scans (incremental scan). Prefers the TMDB id; falls back to a normalized
        title|year so id-less movies still get a consistent key. Mirrors the
        dedup key the recommendations blueprint builds when merging libraries.
        """
        tmdb_id = movie.get('tmdbId')
        if tmdb_id:
            return f"tmdb:{tmdb_id}"
        name = (movie.get('name') or '').strip().lower()
        return f"ty:{name}|{movie.get('year') or ''}"

    def _load_incremental_prior(self, libraries: list[str]) -> dict | None:
        """Return the previous scan result if it can seed an incremental scan,
        else None (caller falls back to a full scan).

        Usable only when the persisted scan covered the same set of libraries,
        carries an ownership fingerprint, and used the current removal behavior.
        """
        prior = config_store.get('last_scan')
        if not isinstance(prior, dict):
            return None
        # Rebuild older scans using the warm cache before carrying their results into quick updates.
        if (not prior.get('rating_filter_complete') or not prior.get('ownership_reconciled')
                or not prior.get('release_filter_complete') or not prior.get('library_provenance_complete')
                or not prior.get('tmdb_lookup_complete')):
            return None
        if not isinstance(prior.get('gaps'), list) or not isinstance(prior.get('owned_keys'), list):
            return None
        if set(prior.get('libraries') or []) != set(libraries):
            return None
        latest = scan_history.latest('movie')
        if latest and latest['status'] in ('error', 'partial') and (
            (latest.get('timestamp') or '') > (prior.get('completed_at') or '')
        ):
            # Keep the verified snapshot available, but check unchanged movies
            # again when a more recent attempt could not verify the library.
            return None
        return prior

    def start_scan(
        self,
        api_key: str,
        owned_movies: list[dict],
        owned_tmdb_ids: set[int],
        show_existing: bool = False,
        library_names: list[str] | None = None,
        incremental: bool = False,
    ) -> bool:
        """Start a library scan in a background thread.

        An additions-only update can merge new movies into a compatible scan.
        Deletions require rediscovering the collections from the remaining
        library, using the warm TMDB cache. Returns whether the scan can merge.
        """
        libraries = list(library_names or [])
        prior = self._load_incremental_prior(libraries) if incremental else None
        if prior and not set(prior['owned_keys']).issubset(self._movie_key(movie) for movie in owned_movies):
            prior = None
        generation = self._scan.begin(
            total=len(owned_movies),
            total_owned=len(owned_tmdb_ids),
            libraries=libraries,
        )
        thread = threading.Thread(
            target=copy_context().run,
            args=(self._run_scan, api_key, owned_movies, owned_tmdb_ids, show_existing, libraries, generation, prior),
            daemon=True,
        )
        thread.start()
        return prior is not None

    def cancel_scan(self) -> bool:
        """Stop the running scan. Returns True if a scan was running."""
        return self._scan.cancel()

    def persist_last_scan(
        self,
        gaps: list[dict] | None,
        owned_movies: list[dict],
        owned_tmdb_ids: set[int],
        libraries: list[str],
        completed_at: str,
        *,
        warning: str = '',
    ) -> None:
        """Persist the `last_scan` blob (+ the owned-library fingerprint used for
        incremental Update diffs). Shared by the manual background scan
        (`_run_scan`) and the scheduled scan so both leave identical state."""
        snapshot = {
            'gaps': gaps or [],
            'total_owned': len(owned_tmdb_ids),
            'libraries': list(libraries),
            'completed_at': completed_at,
            'owned_keys': [self._movie_key(m) for m in owned_movies],
            'rating_filter_complete': True,
            'ownership_reconciled': True,
            'release_filter_complete': True,
            'library_provenance_complete': True,
            'tmdb_lookup_complete': not warning,
        }
        self._persist_gap_scan('last_scan', snapshot, warning)

    @staticmethod
    def _persist_gap_scan(key: str, snapshot: dict, warning: str) -> None:
        """Keep the latest results and preserve a verified snapshot through partial runs."""
        try:
            with _SCAN_SNAPSHOT_WRITE_LOCK:
                previous = config_store.get(key)
                if not isinstance(previous, dict):
                    previous = {}
                if (previous.get('completed_at') or '') > snapshot['completed_at']:
                    return
                if warning:
                    snapshot['scan_warning'] = warning
                    verified = previous.get('last_verified') if previous.get('scan_warning') else previous
                    if verified:
                        snapshot['last_verified'] = verified
                config_store.put(key, snapshot)
        except OSError as e:
            logger.warning("Failed to persist %s: %s", key, e)

    @staticmethod
    def _scan_warning(items: str, checked: int, unchecked: int, gaps: list[dict], problems: list[str]) -> str:
        if not problems:
            return ''
        missing = sum(not gap['owned'] for gap in gaps)
        examples = '; '.join(problems[:5])
        warning = (
            f'Scan completed with warnings. {checked} of {checked + unchecked} {items} checked, '
            f'{unchecked} unchecked, {missing} missing {items} verified. {examples}'
        )
        if len(problems) > 5:
            warning += f' (+{len(problems) - 5} more lookup failures)'
        return redact_sensitive_text(warning)

    def _run_scan(
        self,
        api_key: str,
        owned_movies: list[dict],
        owned_tmdb_ids: set[int],
        show_existing: bool,
        libraries: list[str],
        generation: int,
        prior: dict | None = None,
    ) -> None:
        """Background scan worker. Runs the incremental finder when `prior` is
        supplied, otherwise a full scan; the result handling is identical."""
        try:
            result = self.find_collection_gaps(
                api_key, owned_movies, owned_tmdb_ids, show_existing, generation, prior=prior,
            )
            if result.error:
                raise TmdbMovieLookupError(result.error)
            completed_at = datetime.now(timezone.utc).isoformat()
            self._scan.update(generation, rating_filter_complete=True, scan_warning=result.warning)
            # A newer scan or a cancel superseded us — leave their state alone.
            if not self._scan.finish(generation, gaps=result.gaps,
                                     total_owned=len(owned_tmdb_ids), completed_at=completed_at):
                return
            self.persist_last_scan(result.gaps, owned_movies, owned_tmdb_ids, libraries, completed_at, warning=result.warning)
            missing_gaps = [g for g in result.gaps if not g.get('owned')]
            scan_history.record(
                media_type='movie',
                libraries=libraries,
                total_owned=len(owned_tmdb_ids),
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
            scan_history.record(
                media_type='movie',
                libraries=libraries,
                total_owned=len(owned_tmdb_ids),
                missing=0,
                status='error',
                trigger='manual',
                message=str(e),
            )

    def find_collection_gaps(
        self,
        api_key: str,
        owned_movies: list[dict],
        owned_tmdb_ids: set[int],
        show_existing: bool = False,
        generation: int | None = None,
        *,
        prior: dict | None = None,
    ) -> TmdbGapScanResult:
        """Verify movie ownership and membership before checking collection parts.

        An incremental scan checks additions. If an addition fails, check the
        remaining library using the same results and warm cache so an incomplete
        scan can publish only gaps verified against the current inventory.
        """
        movie_results: dict[int, tuple[int | None, int | None, TmdbMovieLookupError | None]] = {}
        collection_movies: dict[int, list[int]] = {}
        collections: dict[int, dict | TmdbMovieLookupError] = {}
        denied = threading.Event()

        def active() -> bool:
            return not denied.is_set() and self._scan.is_current(generation)

        def resolve(index: int):
            if not active():
                return None
            movie = owned_movies[index]
            tmdb_id = movie.get('tmdbId')
            try:
                tmdb_id = self.resolve_tmdb_id(
                    api_key, tmdb_id, movie.get('imdbId'), movie.get('name'), movie.get('year'),
                )
                collection_id = self._get_collection_id(api_key, tmdb_id) if tmdb_id else None
                return tmdb_id, collection_id, None
            except TmdbMovieLookupError as error:
                if error.status in (401, 403):
                    denied.set()
                return tmdb_id, None, error

        def resolve_movies(pool: ThreadPoolExecutor, indices: list[int]) -> None:
            self._scan.update(generation, total=len(movie_results) + len(indices))
            futures = {pool.submit(resolve, index): index for index in indices}
            for future in as_completed(futures):
                index = futures[future]
                outcome = future.result()
                if outcome is None:
                    continue
                movie_results[index] = outcome
                tmdb_id, collection_id, _ = outcome
                if tmdb_id:
                    owned_tmdb_ids.add(tmdb_id)
                if collection_id:
                    collection_movies.setdefault(collection_id, []).append(index)
                self._scan.update(
                    generation, processed=len(movie_results), current_movie=owned_movies[index].get('name', ''),
                )
            self._scan.update(generation, collections_found=len(collection_movies))

        def fetch(collection_id: int):
            if not active():
                return None
            try:
                return self._get_collection(api_key, collection_id)
            except TmdbMovieLookupError as error:
                if error.status in (401, 403):
                    denied.set()
                return error

        def fetch_collections(pool: ThreadPoolExecutor) -> None:
            futures = {
                pool.submit(fetch, collection_id): collection_id
                for collection_id in collection_movies.keys() - collections.keys()
            }
            for future in as_completed(futures):
                outcome = future.result()
                if outcome is not None:
                    collections[futures[future]] = outcome

        owned_tmdb_ids.update(movie['tmdbId'] for movie in owned_movies if movie.get('tmdbId'))
        prior_keys = set(prior['owned_keys']) if prior else set()
        new_movies = [
            index for index, movie in enumerate(owned_movies) if self._movie_key(movie) not in prior_keys
        ]
        with ThreadPoolExecutor(max_workers=_EXTERNAL_ID_WORKERS) as pool:
            resolve_movies(pool, new_movies)
            fetch_collections(pool)
            if prior and active() and (
                any(error for _, _, error in movie_results.values())
                or any(isinstance(outcome, TmdbMovieLookupError) for outcome in collections.values())
            ):
                prior = None
                resolve_movies(pool, [index for index in range(len(owned_movies)) if index not in movie_results])
                fetch_collections(pool)

        if not self._scan.is_current(generation):
            return TmdbGapScanResult()
        self._save_collection_cache()

        def movie_label(index: int) -> str:
            movie = owned_movies[index]
            tmdb_id = movie_results[index][0]
            label = f'"{movie.get("name") or "Unknown title"}"'
            if movie.get('year'):
                label += f' ({movie["year"]})'
            if tmdb_id:
                label += f', TMDB {tmdb_id}'
            if movie.get('libraries'):
                label += f' in {", ".join(movie["libraries"])}'
            return label

        failed_movies = {index for index, (_, _, error) in movie_results.items() if error}
        unknown_ownership = any(not movie_results[index][0] for index in failed_movies)
        failed_membership_libraries: dict[int, set[str]] = {}
        for index in failed_movies:
            tmdb_id = movie_results[index][0]
            if tmdb_id:
                failed_membership_libraries.setdefault(tmdb_id, set()).update(owned_movies[index].get('libraries') or [])
        problems = [
            f'{movie_label(index)}: {movie_results[index][2]}'
            for index in sorted(failed_movies)
        ]
        for collection_id, outcome in sorted(collections.items()):
            if isinstance(outcome, TmdbMovieLookupError):
                sources = collection_movies[collection_id]
                failed_movies.update(sources)
                problems.append(f'Collection {collection_id} for {movie_label(min(sources))}: {outcome}')

        unchecked = len(failed_movies)
        if denied.is_set():
            error = 'TMDB denied the movie scan. Check the TMDB API key and permissions.'
            return TmdbGapScanResult(error=redact_sensitive_text(f'{error} {"; ".join(problems[:5])}'))
        if unchecked and unchecked == len(owned_movies):
            return TmdbGapScanResult(error=redact_sensitive_text(
                f'TMDB could not verify any movies. {"; ".join(problems[:5])}'
            ))

        owned_title_year = {
            f'{(movie.get("name") or "").strip().lower()}|{str(movie.get("year") or "")[:4]}'
            for index, movie in enumerate(owned_movies)
            if movie.get('name') and not movie_results.get(index, (movie.get('tmdbId'),))[0]
        }
        prior_gaps = prior['gaps'] if prior else []
        previous_libraries: dict[str, set[str]] = {}
        for gap in prior_gaps:
            previous_libraries.setdefault(gap['collectionName'], set()).update(gap.get('libraries') or [])
        affected_names: set[str] = set()
        gaps: list[dict] = []
        for collection_id, data in collections.items():
            if isinstance(data, TmdbMovieLookupError):
                continue
            name = data.get('name', 'Unknown Collection')
            affected_names.add(name)
            libraries = {
                library for index in collection_movies[collection_id]
                for library in owned_movies[index].get('libraries') or []
            }
            libraries.update(previous_libraries.get(name, ()))
            for part in data['parts']:
                libraries.update(failed_membership_libraries.get(part['id'], ()))
            gaps.extend(self._build_gap_entries(data, owned_tmdb_ids, show_existing, owned_title_year, libraries))
        gaps.extend(gap for gap in prior_gaps if gap['collectionName'] not in affected_names)
        if unknown_ownership:
            # An unresolved owned title may be a collection member under a different name.
            gaps = [gap for gap in gaps if gap['owned']]
        gaps.sort(key=lambda gap: (gap['collectionName'], gap['year'], gap['tmdbId']))

        checked = len(owned_movies) - unchecked
        warning = self._scan_warning('movies', checked, unchecked, gaps, problems)
        if unknown_ownership:
            warning += ' Missing results are unavailable until TMDB can identify the affected owned movies.'
        return TmdbGapScanResult(gaps=gaps, warning=warning, checked_count=checked, unchecked_count=unchecked)

    def find_gaps_for_movie(
        self,
        api_key: str,
        tmdb_id: int | None,
        owned_tmdb_ids: set[int],
        show_existing: bool = False,
        imdb_id: str | None = None,
        title: str | None = None,
        year: int | None = None,
    ) -> tuple[list[dict] | None, str | None]:
        """Find collection gaps for a single movie. Uses cached data when available."""
        try:
            tmdb_id = self.resolve_tmdb_id(api_key, tmdb_id, imdb_id, title, year)
            if not tmdb_id:
                return None, "Could not resolve movie to a TMDB ID"

            collection_id = self._get_collection_id(api_key, tmdb_id)
            if not collection_id:
                return [], None

            coll_data = self._get_collection(api_key, collection_id)
        except TmdbMovieLookupError as error:
            return None, str(error)

        results = self._build_gap_entries(coll_data, owned_tmdb_ids, show_existing)
        results.sort(key=lambda r: r["year"])
        return results, None

    def find_similar_movies(
        self, api_key: str, tmdb_id: int, owned_tmdb_ids: set[int],
        owned_title_year: set[str] | None = None, pages: int = 3,
    ) -> tuple[list[dict] | None, str | None]:
        return self._find_recommendations(api_key, tmdb_id, owned_tmdb_ids, owned_title_year, pages, 'movie')

    def find_similar_shows(
        self, api_key: str, tmdb_id: int, owned_tmdb_ids: set[int],
        owned_title_year: set[str] | None = None, pages: int = 3,
    ) -> tuple[list[dict] | None, str | None]:
        return self._find_recommendations(api_key, tmdb_id, owned_tmdb_ids, owned_title_year, pages, 'tv')

    def find_tv_recommendation_gaps(
        self,
        owned_shows: list[dict],
        owned_tmdb_ids: set[int],
        show_existing: bool = False,
        generation: int | None = None,
    ) -> TmdbGapScanResult:
        """Find missing shows from TMDB's localized recommendations feed.

        TMDB has no TV equivalent of movie collections or TheTVDB's official
        franchise lists. Keep each recommendation set grouped under the owned
        show that produced it so the relationship remains clear to the user.
        """
        shows = [show for show in owned_shows if isinstance(show.get('tmdbId'), int)]
        owned_tmdb_ids.update(show['tmdbId'] for show in shows)
        title_year = {
            f"{(show.get('name') or '').strip().lower()}|{show.get('year') or ''}"
            for show in owned_shows
        }
        self._tv_scan.update(generation, phase='shows', total=len(shows), processed=0)
        gaps: list[dict] = []
        failures: dict[int, str] = {}
        denied = threading.Event()

        def fetch(show: dict):
            if denied.is_set() or not self._tv_scan.is_current(generation):
                return None
            try:
                return self._collect_recommendations(
                    self._api_key or '', show['tmdbId'], owned_tmdb_ids, title_year, 1, 'tv', scan=True,
                )
            except TmdbMetadataError as error:
                if error.status in (401, 403):
                    denied.set()
                return error

        processed = 0
        checked = 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(fetch, show): show for show in shows}
            for future in as_completed(futures):
                if not self._tv_scan.is_current(generation):
                    for pending in futures:
                        pending.cancel()
                    return TmdbGapScanResult()
                source = futures[future]
                entries = future.result()
                if entries is None:
                    continue
                processed += 1
                source_name = source.get('name') or ''
                source_libraries = source.get('libraries') or []
                if isinstance(entries, TmdbMetadataError):
                    source_id = source['tmdbId']
                    label = f'"{source_name or "Unknown show"}"'
                    if source.get('year'):
                        label += f' ({source["year"]})'
                    label += f', TMDB {source_id}'
                    if source_libraries:
                        label += f' in {", ".join(source_libraries)}'
                    failures[source_id] = f'{label}: {entries}'
                else:
                    checked += 1
                    for entry in entries:
                        if entry.get('owned') and not show_existing:
                            continue
                        gaps.append({
                            **entry, 'recommendationSource': source_name,
                            'franchiseName': '', 'libraries': source_libraries,
                        })
                self._tv_scan.update(
                    generation,
                    processed=processed,
                    current_show=source.get('name', ''),
                    franchises_found=checked,
                )

        problems = [problem for _, problem in sorted(failures.items())]
        if denied.is_set() or (failures and not checked):
            reason = (
                'TMDB denied the TV recommendation scan. Check the TMDB API key and permissions.'
                if denied.is_set() else 'TMDB could not verify recommendations for any shows.'
            )
            return TmdbGapScanResult(error=redact_sensitive_text(f'{reason} {"; ".join(problems[:5])}'))

        gaps.sort(key=lambda gap: (
            gap.get('recommendationSource', '').casefold(), str(gap.get('year', '')),
        ))
        unchecked = len(failures)
        warning = self._scan_warning('shows', checked, unchecked, gaps, problems)
        return TmdbGapScanResult(gaps=gaps, warning=warning, checked_count=checked, unchecked_count=unchecked)

    @property
    def tv_scan_progress(self) -> dict:
        snapshot = self._tv_scan.snapshot
        return self._tv_scan.completed_snapshot if snapshot['status'] == 'done' else snapshot

    @property
    def last_completed_tv_scan(self) -> dict:
        return self._tv_scan.completed_snapshot

    def start_tv_scan(
        self,
        owned_shows: list[dict],
        owned_tmdb_ids: set[int],
        show_existing: bool = False,
        library_names: list[str] | None = None,
    ) -> None:
        libraries = list(library_names or [])
        generation = self._tv_scan.begin(
            total=len(owned_shows), total_owned=len(owned_tmdb_ids), libraries=libraries,
        )
        threading.Thread(
            target=copy_context().run,
            args=(self._run_tv_scan, list(owned_shows), set(owned_tmdb_ids), show_existing, libraries, generation),
            daemon=True,
        ).start()

    def cancel_tv_scan(self) -> bool:
        return self._tv_scan.cancel()

    def persist_last_tv_scan(
        self, result: TmdbGapScanResult, owned_tmdb_ids: set[int], libraries: list[str], completed_at: str,
    ) -> None:
        self._persist_gap_scan('last_tv_scan_tmdb', {
            'provider': 'tmdb',
            'gaps': result.gaps,
            'total_owned': len(owned_tmdb_ids),
            'libraries': list(libraries),
            'completed_at': completed_at,
        }, result.warning)

    def _run_tv_scan(
        self,
        owned_shows: list[dict],
        owned_tmdb_ids: set[int],
        show_existing: bool,
        libraries: list[str],
        generation: int,
    ) -> None:
        try:
            result = self.find_tv_recommendation_gaps(
                owned_shows, owned_tmdb_ids, show_existing, generation,
            )
            if result.error:
                raise TmdbMetadataError(result.error)
            completed_at = datetime.now(timezone.utc).isoformat()
            self._tv_scan.update(generation, scan_warning=result.warning)
            if not self._tv_scan.finish(
                generation, gaps=result.gaps, total_owned=len(owned_tmdb_ids), completed_at=completed_at,
            ):
                return
            self.persist_last_tv_scan(result, owned_tmdb_ids, libraries, completed_at)
            missing = [gap for gap in result.gaps if not gap.get('owned')]
            scan_history.record(
                media_type='tv', provider='tmdb', libraries=libraries,
                total_owned=len(owned_tmdb_ids), missing=len(missing),
                status='partial' if result.warning else 'success', message=result.warning,
                completed_at=completed_at, gaps=missing,
            )
        except Exception as error:
            if self._tv_scan.fail(generation, str(error)):
                if isinstance(error, TmdbMetadataError):
                    logger.warning('TMDB TV scan failed: %s', error)
                else:
                    logger.exception('TMDB TV scan failed')
                scan_history.record(
                    media_type='tv', provider='tmdb', libraries=libraries,
                    total_owned=len(owned_tmdb_ids), missing=0, status='error',
                    message=str(error),
                )

    def hydrate_tv_gaps(self, gaps: list[dict]) -> list[dict]:
        """TMDB TV history already stores all fields required for display."""
        return list(gaps)

    def get_tv_history_posters(self, series_ids: list[int]) -> dict[int, str | None]:
        if not series_ids or not self._api_key:
            return {}

        def lookup(series_id):
            try:
                response = self._session.get(
                    f"{self._base_url}/tv/{series_id}",
                    params={'api_key': self._api_key, 'language': self._language}, timeout=10,
                )
                if response.status_code != 200:
                    return None
                poster = response.json().get('poster_path')
                return series_id, f"{self._image_base_url}{poster}" if poster else None
            except (requests.RequestException, ValueError):
                return None

        with ThreadPoolExecutor(max_workers=_EXTERNAL_ID_WORKERS) as pool:
            return dict(result for result in pool.map(lookup, series_ids) if result is not None)

    def _find_recommendations(
        self, api_key: str, tmdb_id: int, owned_tmdb_ids: set[int],
        owned_title_year: set[str] | None, pages: int, media_type: str,
    ) -> tuple[list[dict] | None, str | None]:
        try:
            return self._collect_recommendations(
                api_key, tmdb_id, owned_tmdb_ids, owned_title_year, pages, media_type,
            ), None
        except TmdbMetadataError as error:
            return None, str(error)

    def _collect_recommendations(
        self, api_key: str, tmdb_id: int, owned_tmdb_ids: set[int],
        owned_title_year: set[str] | None, pages: int, media_type: str, *, scan: bool = False,
    ) -> list[dict]:
        """Preserve provider order. The looser /similar feed is not a fallback."""
        entries: list[dict] = []
        seen_ids = {tmdb_id}
        page_count = max(1, min(pages, 5))
        path = f'/{media_type}/{tmdb_id}/recommendations'
        date_key = 'first_air_date' if media_type == 'tv' else 'release_date'
        title_key = 'name' if media_type == 'tv' else 'title'

        for page in range(1, page_count + 1):
            params = {'api_key': api_key, 'language': self._language, 'page': page}
            if scan:
                payload = self._request_scan_metadata(path, params)
            else:
                try:
                    response = self._session.get(f'{self._base_url}{path}', params=params, timeout=10)
                    if response.status_code != 200:
                        raise TmdbMetadataError(
                            f'TMDB recommendations request failed on page {page} ({response.status_code}). Please try again.',
                            response.status_code,
                        )
                    payload = response.json()
                except (requests.RequestException, ValueError) as error:
                    logger.warning('TMDB recommendations lookup failed for %s (%s)', tmdb_id, type(error).__name__)
                    raise TmdbMetadataError(
                        f'Failed to fetch recommendations from TMDB on page {page}. Please try again.',
                    ) from None

            results = payload.get('results') if isinstance(payload, dict) else None
            invalid_response = f'TMDB returned invalid recommendations on page {page}. Please try again.'
            if not isinstance(results, list) or any(
                not isinstance(row, dict)
                or not isinstance(row.get(date_key) or '', str)
                or not isinstance(row.get(title_key) or '', str)
                or (scan and (type(row.get('id')) is not int or row['id'] <= 0))
                for row in results
            ):
                raise TmdbMetadataError(invalid_response)
            try:
                total_pages = int(payload.get('total_pages') or 1)
            except (TypeError, ValueError, OverflowError):
                raise TmdbMetadataError(invalid_response) from None

            for movie in results:
                movie_id = movie.get("id")
                if type(movie_id) is not int or not movie_id or movie_id in seen_ids:
                    continue
                seen_ids.add(movie_id)

                release_date = movie.get(date_key) or ""
                title = movie.get(title_key) or "Unknown"
                title_year = f"{title.strip().lower()}|{release_date[:4]}"
                is_owned = movie_id in owned_tmdb_ids
                if not is_owned and owned_title_year:
                    is_owned = title_year in owned_title_year

                poster = movie.get("poster_path")
                entries.append({
                    "tmdbId": movie_id,
                    "name": title,
                    "year": release_date[:4] if release_date else "N/A",
                    "releaseDate": release_date,
                    "posterUrl": f"{self._image_base_url}{poster}" if poster else None,
                    "overview": movie.get("overview", ""),
                    "collectionName": "Similar TV Shows" if media_type == 'tv' else "Similar Movies",
                    "owned": is_owned,
                    "voteAverage": movie.get("vote_average") or 0,
                    "voteCount": movie.get("vote_count") or 0,
                    "genreIds": movie.get("genre_ids") or [],
                    "popularity": movie.get("popularity") or 0,
                })

            if page >= total_pages:
                break

        return entries

    def resolve_tv_tmdb_id(self, tvdb_id=None, imdb_id=None):
        """Resolve an exact external series ID; never guess by title."""
        for external_id, source in ((tvdb_id, 'tvdb_id'), (imdb_id, 'imdb_id')):
            if not external_id:
                continue
            try:
                response = self._session.get(
                    f"{self._base_url}/find/{external_id}",
                    params={'api_key': self.api_key, 'external_source': source},
                    timeout=10,
                )
                response.raise_for_status()
                matches = response.json().get('tv_results') or []
                if len(matches) == 1:
                    return matches[0].get('id'), None
            except (requests.exceptions.RequestException, ValueError):
                return None, 'Failed to resolve the TV show on TMDB. Please try again.'
        return None, 'This TV show has no matching series ID on TMDB.'

    def get_tv_scan_metadata(self, series_id: int) -> dict | None:
        """Return the TMDB fields needed by an episode-completeness scan."""
        series = self._get_tv_metadata(f'/tv/{series_id}', allow_missing=True)
        if series is None:
            return None
        seasons = series.get('seasons')
        if not isinstance(seasons, list) or any(
            not isinstance(season, dict) or type(season.get('season_number')) is not int for season in seasons
        ):
            raise TmdbEpisodeMetadataError('Invalid TMDB season list')
        name = series.get('name') or series.get('original_name') or ''
        if not isinstance(name, str):
            raise TmdbEpisodeMetadataError('Invalid TMDB show name')
        poster = series.get('poster_path')
        return {
            'name': name,
            'seasons': sorted({season['season_number'] for season in seasons}),
            'posterUrl': f'{self._image_base_url}{poster}' if poster else None,
        }

    def get_tv_season_numbers(self, series_id: int) -> list[int] | None:
        metadata = self.get_tv_scan_metadata(series_id)
        return metadata['seasons'] if metadata else None

    def get_tv_season_episodes(self, series_id: int, season_number: int) -> list[dict]:
        data = self._get_tv_metadata(f'/tv/{series_id}/season/{season_number}')
        episodes = data.get('episodes')
        if not isinstance(episodes, list) or any(not isinstance(episode, dict) for episode in episodes):
            raise TmdbEpisodeMetadataError('Invalid TMDB episode list')
        return episodes

    @staticmethod
    def _metadata_retry_delay(retry_after: str | None) -> float:
        if isinstance(retry_after, str) and retry_after:
            try:
                return max(0, float(int(retry_after)))
            except (ValueError, OverflowError):
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    return max(0, retry_at.timestamp() - time.time())
                except (TypeError, ValueError, OverflowError):
                    pass
        return 1

    def _wait_for_metadata_rate_limit(self) -> None:
        while True:
            with self._metadata_rate_limit_lock:
                delay = self._metadata_retry_at - time.monotonic()
            if delay <= 0:
                return
            if delay > _METADATA_RETRY_WAIT_LIMIT:
                raise TmdbMetadataError('HTTP 429', 429)
            time.sleep(delay)

    def _request_scan_metadata(self, path: str, params: dict, *, allow_missing: bool = False) -> dict | None:
        for attempt in range(2):
            self._wait_for_metadata_rate_limit()
            try:
                response = self._session.get(f'{self._base_url}{path}', params=params, timeout=10)
            except requests.Timeout:
                if attempt:
                    raise TmdbMetadataError('TMDB request timed out') from None
                time.sleep(1)
                continue
            except requests.RequestException:
                raise TmdbMetadataError('Could not reach TMDB') from None

            status = response.status_code
            if status == 429:
                delay = self._metadata_retry_delay(response.headers.get('Retry-After'))
                with self._metadata_rate_limit_lock:
                    self._metadata_retry_at = max(self._metadata_retry_at, time.monotonic() + delay)
                if not attempt:
                    continue
            elif 500 <= status < 600 and not attempt:
                delay = self._metadata_retry_delay(response.headers.get('Retry-After'))
                if delay <= _METADATA_RETRY_WAIT_LIMIT:
                    time.sleep(delay)
                    continue
            if status == 404 and allow_missing:
                return None
            if status != 200:
                raise TmdbMetadataError(f'HTTP {status}', status)
            try:
                data = response.json()
            except ValueError:
                raise TmdbMetadataError('TMDB returned an invalid metadata response') from None
            if not isinstance(data, dict):
                raise TmdbMetadataError('TMDB returned an invalid metadata response')
            return data

    def _get_tv_metadata(self, path: str, *, allow_missing: bool = False) -> dict | None:
        try:
            localized = self._request_scan_metadata(
                path, {'api_key': self.api_key, 'language': self._language}, allow_missing=allow_missing,
            )
        except TmdbMetadataError as error:
            raise TmdbEpisodeMetadataError(str(error), error.status) from None
        if localized is None or self._language == 'en':
            return localized

        # TMDB can return a translated record with individual text fields left
        # blank. Fetch the base record only in that case and fill those gaps so
        # episode/season names and summaries always have an original-language
        # fallback.
        def missing_text(value) -> bool:
            if value is None:
                return True
            if isinstance(value, str):
                return not value.strip()
            if isinstance(value, list):
                return any(
                    isinstance(item, dict)
                    and any(missing_text(item.get(key)) for key in ('name', 'overview'))
                    for item in value
                )
            return False

        localized_keys = [key for key in ('name', 'overview', 'episodes') if key in localized]
        if not any(missing_text(localized.get(key)) for key in localized_keys):
            return localized
        try:
            original = self._request_scan_metadata(path, {'api_key': self.api_key})
        except TmdbMetadataError:
            return localized
        for key in ('name', 'overview'):
            if missing_text(localized.get(key)):
                localized[key] = original.get(key)
        if isinstance(localized.get('episodes'), list) and isinstance(original.get('episodes'), list):
            originals = {item.get('id'): item for item in original['episodes'] if isinstance(item, dict)}
            for item in localized['episodes']:
                if not isinstance(item, dict):
                    continue
                source = originals.get(item.get('id'), {})
                for key in ('name', 'overview'):
                    if missing_text(item.get(key)):
                        item[key] = source.get(key)
        return localized

    # -- Actor / actress gaps (issue #49) --
    # Unlike collection gaps (a background scan of the whole library), an actor
    # lookup is search-driven and synchronous: search a person, fetch their
    # filmography, cross-reference owned movies. Mirrors find_gaps_for_movie.

    def _person_summary(self, person: dict) -> dict:
        """Map a TMDB person record to the compact shape the Actors UI uses."""
        known_for = [
            kf.get("title") or kf.get("name")
            for kf in (person.get("known_for") or [])
            if kf.get("title") or kf.get("name")
        ]
        profile = person.get("profile_path")
        return {
            "id": person["id"],
            "name": person.get("name", "Unknown"),
            "profileUrl": f"{self._image_base_url}{profile}" if profile else None,
            "knownFor": ", ".join(known_for[:3]),
            "popularity": person.get("popularity") or 0,
        }

    def search_people(self, query: str) -> list[dict]:
        """Search TMDB for people (actors/actresses) by name.

        TMDB's raw order can bury the recognizable actor under same-named crew, so
        we re-rank the page: exact name match first, then prefix match, then
        Acting-department people over directors/crew, then by popularity — keeping
        a precise match on top while breaking ties toward who the user likely means.
        """
        if not self._api_key or not query:
            return []
        try:
            resp = self._session.get(
                f"{self._base_url}/search/person",
                params={
                    "api_key": self._api_key,
                    "query": query,
                    "language": self._language,
                    "include_adult": "false",
                },
                timeout=10,
            )
            if resp.status_code != 200:
                return []
            results = resp.json().get("results", [])
        except Exception as e:
            logger.warning("TMDB person search failed for '%s': %s", query, e)
            return []

        q = query.strip().lower()

        def rank(person: dict):
            name = (person.get("name") or "").lower()
            return (
                name == q,                                        # exact match
                name.startswith(q),                               # prefix match
                person.get("known_for_department") == "Acting",   # actors over crew
                person.get("popularity") or 0,                    # popularity
            )

        results.sort(key=rank, reverse=True)
        return [self._person_summary(p) for p in results[:10] if p.get("id")]

    def _fetch_title_cast(self, media_type: str, title_id: int) -> list[dict]:
        """Cast list for a single movie/show (TMDB `/{media_type}/{id}/credits`)."""
        try:
            resp = self._session.get(
                f"{self._base_url}/{media_type}/{title_id}/credits",
                params={"api_key": self._api_key, "language": self._language},
                timeout=10,
            )
            if resp.status_code != 200:
                return []
            return resp.json().get("cast", []) or []
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning("Failed to fetch %s %s credits: %s", media_type, title_id, e)
            return []

    def get_popular_people(self, media_type: str = 'movie',
                           force: bool = False) -> tuple[list[dict], float | None, float | None]:
        """Suggested actors for the empty search box, drawn from the top-billed
        cast of currently-popular *movies* or *TV shows* (matching the active tab),
        so the suggestions are on-topic and recognizable rather than TMDB's churny
        global `/person/popular` list. Ranked by how many popular titles a person
        appears in, then billing order, then popularity. `knownFor` shows the
        popular titles they're in. Cached in memory per media type for
        `_POPULAR_CACHE_TTL_SECONDS`; `force=True` bypasses the cache and rebuilds
        now (the manual "Refresh" button).

        Returns `(people, refreshed_at, next_refresh_at)`: `refreshed_at` is the
        Unix epoch the list was built and `next_refresh_at` when it becomes stale
        (`refreshed_at + TTL`), so the UI can show both; both `None` when nothing
        could be fetched. The cache is lazy — it rebuilds on the first request
        after `next_refresh_at`, not on a timer."""
        media_type = 'tv' if str(media_type).lower() == 'tv' else 'movie'
        now = time.time()
        if not force:
            with self._cache_lock:
                entry = self._popular_people_cache.get(media_type)
                if entry and now - entry['at'] < _POPULAR_CACHE_TTL_SECONDS:
                    return entry['people'], entry['at'], entry['at'] + _POPULAR_CACHE_TTL_SECONDS
        if not self._api_key:
            return [], None, None
        try:
            resp = self._session.get(
                f"{self._base_url}/{media_type}/popular",
                params={"api_key": self._api_key, "language": self._language},
                timeout=10,
            )
            if resp.status_code != 200:
                return [], None, None
            titles = [t for t in resp.json().get("results", [])[:12] if t.get("id")]
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning("TMDB popular %s fetch failed: %s", media_type, e)
            return [], None, None

        title_ids = [t["id"] for t in titles]
        title_names = {t["id"]: (t.get("title") or t.get("name") or "") for t in titles}
        with ThreadPoolExecutor(max_workers=_EXTERNAL_ID_WORKERS) as pool:
            cast_lists = list(pool.map(lambda tid: self._fetch_title_cast(media_type, tid), title_ids))

        # Aggregate top-billed cast across the popular titles.
        agg: dict[int, dict] = {}
        for tid, cast in zip(title_ids, cast_lists):
            for member in cast[:10]:  # top-billed only
                pid = member.get("id")
                if not pid:
                    continue
                a = agg.get(pid)
                if a is None:
                    a = {"person": member, "titles": [], "count": 0, "best_order": 999}
                    agg[pid] = a
                a["count"] += 1
                a["best_order"] = min(a["best_order"], member.get("order") or 999)
                name = title_names.get(tid)
                if name and name not in a["titles"]:
                    a["titles"].append(name)

        ranked = sorted(
            agg.values(),
            key=lambda a: (a["count"], -a["best_order"], a["person"].get("popularity") or 0),
            reverse=True,
        )
        people = []
        for a in ranked[:12]:
            p = a["person"]
            profile = p.get("profile_path")
            people.append({
                "id": p["id"],
                "name": p.get("name", "Unknown"),
                "profileUrl": f"{self._image_base_url}{profile}" if profile else None,
                "knownFor": ", ".join(a["titles"][:3]),
                "popularity": p.get("popularity") or 0,
            })

        with self._cache_lock:
            self._popular_people_cache[media_type] = {"people": people, "at": now}
        return people, now, now + _POPULAR_CACHE_TTL_SECONDS

    def _get_person_movie_credits(self, person_id: int) -> dict | None:
        """Fetch a person's profile + movie & TV cast credits in one call, cached.

        The single /person call already returns bio/profile fields and both
        movie and TV credits, so we keep a `details` dict alongside the casts
        for the Actors page (movies or shows) — no extra API call needed.
        """
        with self._cache_lock:
            if person_id in self._person_credits_cache:
                return self._person_credits_cache[person_id]

        try:
            resp = self._session.get(
                f"{self._base_url}/person/{person_id}",
                params={
                    "api_key": self._api_key,
                    "language": self._language,
                    "append_to_response": "movie_credits,tv_credits",
                },
                timeout=10,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception as e:
            logger.warning("Failed to fetch person %s credits: %s", person_id, e)
            return None

        profile = data.get("profile_path")
        credits = {
            "actor_name": data.get("name", "Unknown"),
            "cast": (data.get("movie_credits") or {}).get("cast", []),
            "tv_cast": (data.get("tv_credits") or {}).get("cast", []),
            "details": {
                "id": person_id,
                "name": data.get("name", "Unknown"),
                "profileUrl": f"{self._image_base_url}{profile}" if profile else None,
                "biography": data.get("biography") or "",
                "birthday": data.get("birthday"),
                "deathday": data.get("deathday"),
                "placeOfBirth": data.get("place_of_birth"),
                "knownForDepartment": data.get("known_for_department"),
                "imdbId": data.get("imdb_id"),
            },
        }
        with self._cache_lock:
            self._person_credits_cache[person_id] = credits
        return credits

    def get_person_details(self, person_id: int) -> dict | None:
        """Profile info (photo, bio, born) for the Actors page header, cached."""
        credits = self._get_person_movie_credits(person_id)
        return credits.get("details") if credits else None

    def get_movie_genres(self) -> list[dict]:
        return self.get_genres('movie')

    def get_genres(self, media_type: str = 'movie') -> list[dict]:
        """Genre IDs differ between movies and TV; cache each language/type."""
        if media_type not in ('movie', 'tv'):
            return []
        key = (media_type, self._language)
        with self._cache_lock:
            if key in self._genre_cache:
                return self._genre_cache[key]
        if not self._api_key:
            return []
        genres: list[dict] = []
        try:
            resp = self._session.get(
                f"{self._base_url}/genre/{media_type}/list",
                params={"api_key": self._api_key, "language": self._language},
                timeout=10,
            )
            if resp.status_code == 200:
                genres = resp.json().get("genres", [])
            else:
                return []
        except Exception as e:
            logger.warning("Failed to fetch TMDB genres: %s", e)
            return []
        with self._cache_lock:
            self._genre_cache[key] = genres
        return genres

    def _is_minor_credit(self, credit: dict, release_date: str) -> bool:
        """Whether a credit is bonus content rather than a real acting role.

        Featurettes, DVD extras, "making-of" docs, and "as themselves" tribute /
        talk-show appearances pollute TMDB's movie_credits cast list. We hide
        these by default so an actor's filmography reads as actual films.
        """
        # Undated credits (no release date at all) are unconfirmed /
        # in-development / rumored projects — not a dated upcoming film.
        if not release_date:
            return True
        if credit.get("video"):
            return True
        character = (credit.get("character") or "")
        if "uncredited" in character.lower() or _SELF_APPEARANCE_RE.search(character):
            return True
        if _MINOR_GENRE_IDS.intersection(credit.get("genre_ids") or []):
            return True
        # Obscure, already-released titles with almost no votes are typically
        # extras; unreleased real films (0 votes yet) are exempt.
        if self._is_released(release_date) and (credit.get("vote_count") or 0) < _MINOR_VOTE_THRESHOLD:
            return True
        return False

    def _build_actor_gap_entries(
        self,
        cast: list[dict],
        actor_name: str,
        owned_tmdb_ids: set[int],
        owned_title_year: set[str],
        show_existing: bool,
        include_minor: bool = False,
    ) -> list[dict]:
        """Build gap entries from an actor's cast credits (one per movie).

        Mirrors `_build_gap_entries`, using the actor's name as the group
        (`collectionName`) so the frontend Gap normalization, export, and Radarr
        all work unchanged. No rating quality filter — a filmography is bounded;
        owned/future/ignore are client-side toggles. Bonus content (featurettes,
        making-of, "as themselves") is dropped unless `include_minor` is set, and
        owned titles are always kept regardless.
        """
        entries = []
        seen: set[int] = set()
        for credit in cast:
            movie_id = credit.get("id")
            if not movie_id or movie_id in seen:
                continue
            if credit.get("adult"):
                continue
            title = credit.get("title") or credit.get("original_title")
            if not title:
                continue
            seen.add(movie_id)

            release_date = credit.get("release_date") or ""
            year = release_date[:4] if release_date else "N/A"
            # Cheap fallback for owned movies that lack a TMDB guid.
            name_key = f"{title.strip().lower()}|{year if year != 'N/A' else ''}"
            is_owned = movie_id in owned_tmdb_ids or name_key in owned_title_year

            # Hide bonus content by default, but never hide something you own.
            if not is_owned and not include_minor and self._is_minor_credit(credit, release_date):
                continue
            if not show_existing and is_owned:
                continue

            poster = credit.get("poster_path")
            entries.append({
                "tmdbId": movie_id,
                "name": title,
                "year": year,
                "releaseDate": release_date,
                "posterUrl": f"{self._image_base_url}{poster}" if poster else None,
                "overview": credit.get("overview", ""),
                "collectionName": actor_name,
                "owned": is_owned,
                "voteAverage": credit.get("vote_average") or 0,
                "voteCount": credit.get("vote_count") or 0,
                "genreIds": credit.get("genre_ids") or [],
                "popularity": credit.get("popularity") or 0,
            })
        return entries

    def get_actor_gaps(
        self,
        person_id: int,
        owned_tmdb_ids: set[int],
        owned_movies: list[dict] | None = None,
        show_existing: bool = True,
        include_minor: bool = False,
    ) -> tuple[list[dict] | None, str | None]:
        """Find owned/missing movies for an actor's cast filmography.

        By default, bonus content (featurettes, making-of docs, "as themselves"
        appearances) is excluded; pass include_minor=True to include it.
        """
        if not self._api_key:
            return None, "No TMDB API key configured"

        credits = self._get_person_movie_credits(person_id)
        if credits is None:
            return None, "Failed to fetch the actor's filmography"

        # Cheap title|year index so owned movies lacking a TMDB guid still match.
        owned_title_year: set[str] = set()
        for movie in owned_movies or []:
            name = (movie.get("name") or "").strip().lower()
            year = str(movie.get("year") or "")[:4]
            if name:
                owned_title_year.add(f"{name}|{year}")

        entries = self._build_actor_gap_entries(
            credits.get("cast", []),
            credits.get("actor_name", "Unknown"),
            owned_tmdb_ids,
            owned_title_year,
            show_existing,
            include_minor,
        )
        # Chronological, with undated titles last.
        entries.sort(key=lambda e: (e["year"] == "N/A", e["year"]))
        return entries, None

    # -- Actor / actress TV gaps --
    # The TV counterpart of get_actor_gaps: an actor's TV credits cross-checked
    # against owned shows. Resolve external IDs before filtering so owned
    # titles are recognized even when only a TVDB or IMDb ID matches.

    def _build_actor_tv_gap_entries(
        self,
        tv_cast: list[dict],
        actor_name: str,
        owned_tmdb_ids: set[int],
        owned_title_year: set[str],
        show_existing: bool,
        include_minor: bool = False,
    ) -> list[dict]:
        """Build TV gap entries from an actor's TV cast credits (one per show)."""
        entries = []
        seen: set[int] = set()
        for credit in tv_cast:
            show_id = credit.get("id")
            if not show_id or show_id in seen:
                continue
            if credit.get("adult"):
                continue
            name = credit.get("name") or credit.get("original_name")
            if not name:
                continue
            seen.add(show_id)

            air_date = credit.get("first_air_date") or ""
            year = air_date[:4] if air_date else "N/A"
            name_key = f"{name.strip().lower()}|{year if year != 'N/A' else ''}"
            is_owned = show_id in owned_tmdb_ids or name_key in owned_title_year

            if not is_owned and not include_minor and self._is_minor_credit(credit, air_date):
                continue
            if not show_existing and is_owned:
                continue

            poster = credit.get("poster_path")
            entries.append({
                "tmdbId": show_id,
                "name": name,
                "year": year,
                "releaseDate": air_date,
                "posterUrl": f"{self._image_base_url}{poster}" if poster else None,
                "overview": credit.get("overview", ""),
                "collectionName": actor_name,
                "owned": is_owned,
                "voteAverage": credit.get("vote_average") or 0,
                "voteCount": credit.get("vote_count") or 0,
                "genreIds": credit.get("genre_ids") or [],
                "popularity": credit.get("popularity") or 0,
            })
        return entries

    def get_actor_tv_gaps(
        self,
        person_id: int,
        owned_tmdb_ids: set[int],
        owned_shows: list[dict] | None = None,
        show_existing: bool = True,
        include_minor: bool = False,
    ) -> tuple[list[dict] | None, str | None]:
        """Find owned/missing TV shows for an actor's TV credits.

        Entries carry TMDB, TVDB and IMDb IDs for ownership, links and Sonarr.
        """
        if not self._api_key:
            return None, "No TMDB API key configured"

        credits = self._get_person_movie_credits(person_id)
        if credits is None:
            return None, "Failed to fetch the actor's filmography"

        owned_title_year: set[str] = set()
        for show in owned_shows or []:
            name = (show.get("name") or "").strip().lower()
            year = str(show.get("year") or "")[:4]
            if name:
                owned_title_year.add(f"{name}|{year}")

        tv_cast = credits.get("tv_cast", [])
        tmdb_ids = list(dict.fromkeys(
            credit['id'] for credit in tv_cast
            if credit.get('id') and not credit.get('adult')
            and (credit.get('name') or credit.get('original_name'))
        ))
        external_ids = dict(zip(tmdb_ids, self.get_tv_external_ids_batch(tmdb_ids)))
        owned_external_ids = {
            key: {str(show[key]) for show in owned_shows or [] if show.get(key)}
            for key in ('tvdbId', 'imdbId')
        }
        # Match IDs before applying show_existing / include_minor. Otherwise an
        # owned minor credit could be discarded before we recognize it as owned.
        matched_ids = set(owned_tmdb_ids)
        for tmdb_id, ids in external_ids.items():
            if any(ids.get(key) and str(ids[key]) in values
                   for key, values in owned_external_ids.items()):
                matched_ids.add(tmdb_id)

        entries = self._build_actor_tv_gap_entries(
            tv_cast,
            credits.get("actor_name", "Unknown"),
            matched_ids,
            owned_title_year,
            show_existing,
            include_minor,
        )
        for entry in entries:
            ids = external_ids.get(entry['tmdbId'], {})
            entry['tvdbId'] = ids.get('tvdbId')
            entry['imdbId'] = ids.get('imdbId')
        entries.sort(key=lambda e: (e["year"] == "N/A", e["year"]))
        return entries, None

    def get_tv_external_ids(self, tmdb_tv_id: int) -> dict:
        """Resolve a TMDB TV id to {tvdbId, imdbId}, cached.

        TheTVDB id powers Sonarr / the ignore list / links; the IMDb id lets us
        show IMDb ratings for shows. Both come from one external_ids call.
        """
        empty = {"tvdbId": None, "imdbId": None}
        if not tmdb_tv_id:
            return empty
        with self._cache_lock:
            if tmdb_tv_id in self._tv_external_cache:
                return self._tv_external_cache[tmdb_tv_id]
        data = self._fetch_external_ids("tv", tmdb_tv_id)
        if data is None:
            return empty
        try:
            raw_tvdb = data.get("tvdb_id")
            result = {
                "tvdbId": int(raw_tvdb) if raw_tvdb else None,
                "imdbId": data.get("imdb_id") or None,
            }
        except (ValueError, TypeError) as e:
            logger.warning("Bad tvdb_id for TMDB show %s: %s", tmdb_tv_id, e)
            return empty
        with self._cache_lock:
            self._tv_external_cache[tmdb_tv_id] = result
            self._tv_external_cache_ts[tmdb_tv_id] = time.time()
            self._id_cache_dirty = True
        return result

    def get_tv_external_ids_batch(self, tmdb_tv_ids: list[int]) -> list[dict]:
        """Resolve a batch of TMDB TV ids to {tvdbId, imdbId} concurrently (order
        preserved), persisting any newly-resolved ids. Used by actor TV gaps.
        """
        return self._resolve_external_batch(self.get_tv_external_ids, tmdb_tv_ids)
