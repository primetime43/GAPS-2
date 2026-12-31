"""Observations are scoped to a completed inventory, never to filtered results."""
import hashlib
import json
import logging
from datetime import datetime, timezone

from app.services import config_store as config, exclusion_store as store

logger = logging.getLogger(__name__)


def automatic():
    return config.get('preferences', {}).get('orphanCleanup') == 'automatic'


def revision(db, owner):
    # Re-adding an identical rule produces a new encrypted block.
    digest = hashlib.sha256(owner.encode())
    for data, in db.execute('SELECT data FROM rules WHERE owner=? ORDER BY part', (owner,)):
        digest.update(data)
    return digest.hexdigest()


def begin(owner):
    token = config.exclusion_token()
    if not token:
        return None
    with store.connection(token) as db:
        rules = store.read(db, owner, {})
        if not rules:
            return None
        return owner, revision(db, owner), rules, automatic()


def finish(start, generation, libraries, missing):
    if not start or not libraries:
        return
    owner, before, original, auto = start
    rules = original.copy()
    remove = auto and automatic()
    with store.connection(config.exclusion_token()) as db:
        db.execute('BEGIN IMMEDIATE')
        if revision(db, owner) != before:
            return
        state = store.read(db, 'seen/' + owner, {})
        if not set(state.get('libraries', ())).issubset(libraries):
            return
        if state.get('generation') == generation:
            return
        previous = state.get('absent', {})
        now = datetime.now(timezone.utc).isoformat()
        absent = {}
        for key in missing:
            if key not in rules:
                continue
            if key in previous and remove:
                del rules[key]
            else:
                absent[key] = now
        if remove and previous.keys() & missing:
            store.write(db, owner, rules)
        store.write(db, 'seen/' + owner, dict(generation=generation, absent=absent,
                                             libraries=sorted(libraries)))
    if owner.startswith('episodes/'):
        with config._cache_lock:
            config._episode_views.pop(owner.split('/', 1)[1], None)


def allow(owner, libraries):
    with store.connection(config.exclusion_token()) as db:
        old = store.read(db, 'seen/' + owner, {})
        return set(old.get('libraries', ())).issubset(libraries)


def audio_missing(snapshot, start, libraries):
    if not allow(start[0], libraries):
        return None
    db, run = snapshot.db, snapshot.run
    metadata = json.loads(db.execute('SELECT metadata FROM audio_runs WHERE run=?', (run,)).fetchone()[0])
    if metadata.get('collectionWarning'):
        return None
    missing = set(start[2])
    # Empty providers may indicate an unmounted volume. Never prune on that evidence alone.
    if not snapshot.count or not snapshot.populated_libraries.issuperset(range(len(libraries))):
        return None
    for sql in ("SELECT 'item/' || media_id FROM audio_movies WHERE run=?",
                "SELECT key FROM audio_labels WHERE run=?",
                "SELECT 'collection/' || group_id FROM audio_groups WHERE run=? AND complete=1"):
        missing.difference_update(row[0] for row in db.execute(sql, (run,)))
    return missing


def publish(*args):
    try:
        finish(*args)
    except Exception:
        logger.warning('Orphan maintenance deferred after scan publication', exc_info=True)


def marks(owner):
    token = config.exclusion_token()
    if not token:
        return {}
    with store.connection(token) as db:
        return store.read(db, 'seen/' + owner, {}).get('absent', {})


def listing(owner, search, expected=None, specials=True):
    """Compare the exact filtered selection before a manual delete, including off-page rows."""
    token = config.exclusion_token()
    if not token:
        return dict(total=0) if expected is None else None
    with store.connection(token) as db:
        db.execute('BEGIN IMMEDIATE' if expected is not None else 'BEGIN')
        rules = store.read(db, owner, {})
        state = store.read(db, 'seen/' + owner, {})
        absent = state.get('absent', {})
        digest = hashlib.sha256((revision(db, owner) + revision(db, 'seen/' + owner)).encode())
        search = search.strip().casefold()
        total = 0
        for key, stamp in list(absent.items()):
            if key not in rules:
                continue
            value = rules[key]
            title = value.get('name', '') if isinstance(value, dict) else value
            if not specials and isinstance(value, dict) and value.get('season') == 0:
                continue
            if search not in title.casefold():
                continue
            digest.update(json.dumps(key).encode())
            total += 1
            if expected is not None:
                del absent[key]
                del rules[key]
        if expected is not None:
            if not total or expected != digest.hexdigest():
                return None
            store.write(db, owner, rules)
            store.write(db, 'seen/' + owner, state)
    if expected is not None and owner.startswith('episodes/'):
        with config._cache_lock:
            config._episode_views.pop(owner.split('/', 1)[1], None)
    return dict(total=total, version=digest.hexdigest(), automatic=automatic())
