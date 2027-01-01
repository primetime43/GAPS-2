"""Unified scan history shared by manual and scheduled scans, movies and TV.

Each completed scan appends a single entry so the dashboard can render a
"recent scans" list across both media types and the scan-history page can
export the gaps that were found.
"""

import json
import logging
import re
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone

from app.services import config_store, movie_store
from app.services.redaction import redact_sensitive_text, redact_text_field

logger = logging.getLogger(__name__)

HISTORY_KEY = 'scan_history'
MAX_HISTORY = 50

# Serializes record()'s load/insert/put so two scans completing concurrently
# (e.g. scheduled movie + TV jobs, or a manual scan finishing alongside a
# scheduled one) can't both load the same history and lose one entry when the
# later put() overwrites the earlier.
_RECORD_LOCK = threading.Lock()


def _is_future_release(gap: dict, today: str, current_year: int) -> bool:
    """Whether a gap is an unreleased/future title.

    Mirror of `isFutureRelease` in
    frontend/src/app/components/recommended/recommended.component.ts — kept in
    sync so scheduled scans count gaps the same way the dashboard displays them.
    Prefer an exact date (movie release / TV first-aired); with no date, fall
    back to the year, the same for movies and TV. Without a usable year, treat
    the title as unreleased until a release is known.
    """
    release_date = gap.get('releaseDate') or ''
    if release_date:
        return release_date[:10] > today
    try:
        year = int(str(gap.get('year'))[:4])
    except (TypeError, ValueError):
        return True
    return year <= 0 or year > current_year


def _actionable(media_type, gaps, provider):
    """Filter a not-owned 'missing' list down to the gaps a user would act on,
    the same way the dashboard does — so manual and scheduled scans report
    identical counts (issue #47 follow-up):

    - the ignore list (`ignored_movies`/`ignored_shows`) is always applied;
    - confirmed future premieres are excluded for TV;
    - future movies are dropped when `hideFutureReleasesByDefault` is set.

    Rating/vote thresholds are view filters; retain those titles in history.
    Scheduled notification thresholds are applied separately by the caller.
    """
    is_movie = media_type != 'tv'
    tmdb_tv = not is_movie and provider == 'tmdb'
    id_key = 'tmdbId' if is_movie or tmdb_tv else 'tvdbId'
    ignored_key = 'ignored_movies' if is_movie else ('ignored_tmdb_shows' if tmdb_tv else 'ignored_shows')
    ignored = set(config_store.get(ignored_key, []) or [])
    result = (g for g in gaps if g.get(id_key) not in ignored)

    prefs = config_store.get('preferences', {}) or {}
    if not is_movie or prefs.get('hideFutureReleasesByDefault'):
        now = datetime.now(timezone.utc)
        today = now.strftime('%Y-%m-%d')
        if is_movie:
            result = (g for g in result if not _is_future_release(g, today, now.year))
        else:
            result = (g for g in result if not _is_unaired_show(g, today, now.year))
    return result


class _ScheduledRows(movie_store.HistoryRows):
    """One bounded, immutable selection for the archive, counts and notifications."""

    def __init__(self, media_type, provider, selected):
        self.media_type = media_type
        self.provider = provider
        super().__init__(_strip_gap(media_type, gap, provider) for gap in selected)


def actionable_missing(media_type, gaps, provider=None):
    selected = _actionable(media_type, (g for g in gaps if not g.get('owned')), provider)
    if isinstance(gaps, movie_store.Rows):
        return _ScheduledRows(media_type, provider or ('tmdb' if media_type == 'movie' else 'tvdb'), selected)
    return list(selected)


def _is_unaired_show(gap: dict, today: str, year: int) -> bool:
    """Treat an unknown premiere as eligible until metadata proves otherwise."""
    first_aired = str(gap.get('releaseDate') or '')[:10]
    if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', first_aired):
        return first_aired > today
    release_year = str(gap.get('year') or '')[:4]
    return bool(re.fullmatch(r'[0-9]{4}', release_year)) and int(release_year) > year


def _strip_gap(media_type: str, gap: dict, provider: str | None = None) -> dict:
    """Keep compact export/display fields, including posters independently of caches."""
    # Preserve absence for legacy gaps so reopening can retry a failed lookup.
    poster = {'posterUrl': gap['posterUrl']} if 'posterUrl' in gap else {}
    if media_type == 'tv':
        return {
            **poster,
            'tvdbId': gap.get('tvdbId'),
            'tmdbId': gap.get('tmdbId'),
            'imdbId': gap.get('imdbId'),
            'name': gap.get('name', ''),
            'year': gap.get('year', ''),
            'releaseDate': gap.get('releaseDate', ''),
            'overview': gap.get('overview', ''),
            'slug': gap.get('slug'),
            'franchiseName': gap.get('franchiseName', ''),
            'recommendationSource': gap.get('recommendationSource'),
            'libraries': list(gap.get('libraries') or []),
            'owned': bool(gap.get('owned', False)),
        }
    return {
        **poster,
        'tmdbId': gap.get('tmdbId'),
        'name': gap.get('name', ''),
        'year': gap.get('year', ''),
        'collectionName': gap.get('collectionName', ''),
        'libraries': list(gap.get('libraries') or []),
        'owned': bool(gap.get('owned', False)),
        # Keep rating fields even after the collection cache expires, so saved
        # results can still be filtered without another scan or network lookup.
        'releaseDate': gap.get('releaseDate'),
        'voteAverage': gap.get('voteAverage'),
        'voteCount': gap.get('voteCount'),
    }


def record(
    media_type: str,
    libraries: list[str],
    total_owned: int,
    missing: int,
    status: str = 'success',
    trigger: str = 'manual',
    message: str = '',
    completed_at: str | None = None,
    gaps: list[dict] | None = None,
    provider: str | None = None,
) -> None:
    """Append a scan record to the persistent history (capped at MAX_HISTORY).

    When a gap list is provided it's reduced to actionable gaps (see
    `actionable_missing`) and the missing count is derived from it, so every
    recorded scan — manual or scheduled — reports the same figure the user
    sees on the dashboard.
    """
    mt = 'tv' if media_type == 'tv' else 'movie'
    normalized_provider = ('tmdb' if provider == 'tmdb' else 'tvdb') if mt == 'tv' else 'tmdb'
    if (isinstance(gaps, _ScheduledRows) and gaps.media_type == mt
            and gaps.provider == normalized_provider):
        # Already filtered and stripped. Publish the exact set counted by
        # this job, even if preferences change while the scan is finishing.
        stored = gaps
        missing = len(stored)
    elif gaps is not None:
        selected = _actionable(mt, gaps, normalized_provider)
        reduced = (_strip_gap(mt, g, normalized_provider) for g in selected if not g.get('owned'))
        stored = movie_store.HistoryRows(reduced) if isinstance(gaps, movie_store.Rows) else list(reduced)
        missing = len(stored)
    else:
        stored = []
    entry = {
        'id': uuid.uuid4().hex,
        'timestamp': completed_at or datetime.now(timezone.utc).isoformat(),
        'mediaType': mt,
        'provider': normalized_provider,
        'libraries': list(libraries or []),
        'totalOwned': int(total_owned or 0),
        'missing': int(missing or 0),
        'status': status,
        'trigger': trigger,  # 'manual' | 'scheduled'
        'message': redact_sensitive_text(message),
        'gaps': stored,
        'rating_filter_complete': mt == 'movie',
    }
    try:
        with _RECORD_LOCK:
            history = _load_raw()
            history.insert(0, entry)
            del history[MAX_HISTORY:]
            config_store.put(HISTORY_KEY, history)
    except OSError as e:
        if status in ('success', 'partial'):
            raise
        logger.warning("Failed to persist scan history: %s", e)


def _load_raw() -> list[dict]:
    raw = config_store.get(HISTORY_KEY)
    return list(raw) if isinstance(raw, list) else []


def merge_legacy(saved, incoming):
    """Reconcile a single server's JSON and SQLite histories before workers start."""
    entries = {}
    conflict = False
    missing_id = False
    for source in (saved, incoming):
        for entry in source:
            identity = entry.get('id')
            if not isinstance(identity, str) or not identity:
                # Finish validating the JSON stream before classifying it.
                missing_id = True
                continue
            previous = entries.setdefault(identity, entry)
            # Rows compares lazily. Keep existing immutable snapshots and
            # protect divergent originals for a separate recovery decision.
            if previous != entry:
                conflict = True
    if missing_id:
        raise ValueError('Missing legacy scan identity')

    def completed(entry):
        stamp = entry.get('timestamp')
        if not stamp:
            return datetime.min.replace(tzinfo=timezone.utc)
        value = datetime.fromisoformat(stamp)
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    merged = sorted(entries.values(), key=completed, reverse=True)
    return merged[:MAX_HISTORY], conflict


def _summary(entry: dict) -> dict:
    """Strip the gap list for list responses, exposing hasGaps as a flag."""
    summary = {k: v for k, v in entry.items() if k != 'gaps'}
    summary['hasGaps'] = bool(entry.get('gaps'))
    return redact_text_field(summary, 'message')


def load(
    media_type: str | None = None,
    limit: int | None = None,
    include_gaps: bool = False,
) -> list[dict]:
    """Return scan history, newest first, optionally filtered by media type.

    Gaps are stripped by default so the list endpoint stays small; pass
    include_gaps=True when callers actually need them.
    """
    history = _load_raw()
    if media_type in ('movie', 'tv'):
        history = [e for e in history if e.get('mediaType') == media_type]
    if isinstance(limit, int) and limit > 0:
        history = history[:limit]
    if include_gaps:
        return [redact_text_field(entry, 'message') for entry in history]
    return [_summary(entry) for entry in history]


def latest(media_type: str) -> dict | None:
    """Return the newest entry summary for the given media type."""
    for entry in _load_raw():
        if entry.get('mediaType') == media_type:
            return _summary(entry)
    return None


def get_by_id(entry_id: str) -> dict | None:
    """Return a single entry (with gaps) by its id, or None."""
    for entry in _load_raw():
        if entry.get('id') == entry_id:
            return redact_text_field(entry, 'message')
    return None


def reopen(entry_id, media_type, provider, stored, hydrate, poster_loader):
    """Hydrate in batches. Remember failed lookups only for this request."""
    key = 'tmdbId' if media_type != 'tv' or provider == 'tmdb' else 'tvdbId'
    needs_save = False

    def hydrated(db):
        nonlocal needs_save
        for batch in movie_store.batches(stored):
            needs_save |= any('posterUrl' not in gap for gap in batch)
            gaps = hydrate(batch)
            missing = dict.fromkeys(g[key] for g in gaps if 'posterUrl' not in g and g.get(key))
            if missing:
                marks = ','.join('?' for _ in missing)
                known = dict(db.execute(f'SELECT id, poster FROM attempts WHERE id IN ({marks})', tuple(missing)))
                ids = [i for i in missing if i not in known]
                if ids:
                    loaded = poster_loader(ids)
                    new = {i: json.dumps(loaded[i]) if i in loaded else None for i in ids}
                    with db:
                        db.executemany('INSERT INTO attempts VALUES (?,?)', new.items())
                    known.update(new)
                for gap in gaps:
                    poster = known.get(gap.get(key))
                    if poster is not None:
                        gap['posterUrl'] = json.loads(poster)
            yield from gaps

    with closing(movie_store.workspace()) as db:
        db.execute('CREATE TABLE attempts (id PRIMARY KEY, poster TEXT)')
        result = movie_store.Rows(hydrated(db))
    if needs_save:
        save_posters(entry_id, media_type, result, provider)
    return result


def save_posters(entry_id, media_type, gaps, provider=None):
    """Merge recovered posters into the current history, preserving newer scans."""
    key = 'tmdbId' if media_type != 'tv' or provider == 'tmdb' else 'tvdbId'
    with closing(movie_store.workspace()) as db:
        db.execute('CREATE TABLE posters (id TEXT PRIMARY KEY, poster TEXT)')
        with db:
            db.executemany('INSERT OR REPLACE INTO posters VALUES (?,?)', (
                (json.dumps(g.get(key)), json.dumps(g['posterUrl'])) for g in gaps if 'posterUrl' in g
            ))
        if not db.total_changes:
            return

        changed = False

        def merge(stored):
            nonlocal changed
            for gap in stored:
                if 'posterUrl' not in gap:
                    row = db.execute('SELECT poster FROM posters WHERE id=?', (json.dumps(gap.get(key)),)).fetchone()
                    if row:
                        gap = dict(gap, posterUrl=json.loads(row[0]))
                        changed = True
                yield gap

        try:
            with _RECORD_LOCK:
                history = _load_raw()
                for entry in history:
                    if entry.get('id') == entry_id:
                        stored = entry.get('gaps') or []
                        build = movie_store.Rows if isinstance(stored, movie_store.Rows) else list
                        entry['gaps'] = build(merge(stored))
                        if changed:
                            config_store.put(HISTORY_KEY, history)
                        break
        except OSError as e:
            logger.warning("Failed to save scan history posters: %s", e)
