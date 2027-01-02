import base64
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import re
import sqlite3
from contextlib import closing
from datetime import datetime
import threading
import uuid
from collections.abc import Mapping
from functools import cached_property
from types import MappingProxyType

from cryptography.fernet import Fernet, InvalidToken

from app.services import exclusion_store
from app.services import movie_store
from app.services.metadata_store import Catalog
from app.services.media_servers import scan_scope
from app.services.redaction import remember_configured_secrets

logger = logging.getLogger(__name__)

_KEY_ENV_VAR = 'GAPS2_CONFIG_KEY'
_KEY_FILE_ENV_VAR = 'GAPS2_CONFIG_KEY_FILE'

# Serializes the read-modify-write in put/remove so concurrent writers
# (request thread + scheduled-scan thread + scan-completion thread) can't
# clobber each other's keys.
_WRITE_LOCK = threading.Lock()
# Keep sidecar migration, reads, writes, and removal ordered. Migration also
# takes _WRITE_LOCK when removing the encrypted copy, so use a separate lock.
_SIDECAR_LOCK = threading.Lock()


def _get_base_dir():
    """Return the backend root for source and Docker installs."""
    return os.path.dirname(os.path.dirname(os.path.dirname(__file__)))


_DATA_DIR = os.path.join(_get_base_dir(), 'data')
_CONFIG_FILE = os.path.join(_DATA_DIR, 'config.enc')
_KEY_FILE = os.path.join(_DATA_DIR, '.config.key')


def _ensure_dir():
    os.makedirs(_DATA_DIR, exist_ok=True)


def data_dir() -> str:
    """Return the data directory path, creating it if needed.

    Exposed for other services that need to persist sidecar files (e.g. a
    plain-JSON cache) into the same directory that holds config.enc.
    """
    _ensure_dir()
    return _DATA_DIR


def _legacy_machine_key() -> bytes:
    """Pre-keyfile key derived from hostname + MAC.

    Kept only as a one-time migration fallback so installs that pre-date the
    keyfile can still decrypt their existing config.enc. Container deployments
    broke under this scheme because hostname and MAC change on every recreate
    (issue #36), so new installs use a random keyfile instead.
    """
    node = platform.node()
    mac = hex(uuid.getnode())
    seed = f"gaps2-{node}-{mac}".encode()
    digest = hashlib.sha256(seed).digest()
    return base64.urlsafe_b64encode(digest[:32])


def _load_keyfile():
    try:
        with open(_KEY_FILE, 'rb') as f:
            return f.read().strip()
    except FileNotFoundError:
        return None
    except OSError:
        raise RuntimeError('Could not read .config.key. Restore access and restart GAPS.') from None


def _write_keyfile(key: bytes) -> None:
    _ensure_dir()
    with open(_KEY_FILE, 'xb') as f:
        f.write(key)
    try:
        os.chmod(_KEY_FILE, 0o600)
    except OSError:
        # Windows chmod is best-effort; the key file still lives in a user-owned dir.
        pass


def _resolve_key():
    """Return (active_fernet_key, allow_legacy_migration).

    Resolution order:
      1. GAPS2_CONFIG_KEY env var — explicit override for advanced deployments.
      2. External key file or mounted Docker secret.
      3. Existing keyfile at <data>/.config.key.
      4. No key yet. Generate one only for a fresh install or a valid legacy migration.
    """
    env_key = os.environ.get(_KEY_ENV_VAR)
    if env_key:
        return env_key.strip().encode(), True

    external_path = os.environ.get(_KEY_FILE_ENV_VAR)
    if external_path:
        try:
            with open(external_path, 'rb') as key_file:
                return key_file.read(256).strip(), True
        except OSError:
            raise RuntimeError('Could not read GAPS2_CONFIG_KEY_FILE.') from None

    existing = _load_keyfile()
    if existing is not None:
        return existing, False

    return None, True


_active_key, _allow_legacy_migration = _resolve_key()
try:
    _fernet = Fernet(_active_key) if _active_key is not None else None
except ValueError:
    raise RuntimeError('Invalid configuration encryption key. Restore the correct key and restart GAPS.') from None
_legacy_fernet = Fernet(_legacy_machine_key())

# In-memory cache of the decrypted config. config.enc is only written through
# save() within this process, so the cache stays authoritative — we refresh it
# on every write rather than expiring it. This avoids re-reading and
# Fernet-decrypting the whole blob (which holds last_scan's full gap list and
# scan_history) on every get(), a hot path during scans and per request.
# `None` means "not loaded yet". `_cache_lock` serializes initialization and saves.
_cache: dict | None = None
_cache_lock = threading.Lock()


def _decode_config(plaintext: bytes) -> dict:
    try:
        data = json.loads(plaintext)
    except (ValueError, RecursionError):
        raise RuntimeError('Could not parse config.enc. Restore a valid backup and restart GAPS.') from None
    if not isinstance(data, dict):
        raise RuntimeError('Invalid settings in config.enc. Restore a valid backup and restart GAPS.')
    return data


def _read_and_decrypt() -> dict:
    """Read config.enc and migrate a valid legacy file. Only absence means a fresh install."""
    try:
        with open(_CONFIG_FILE, 'rb') as f:
            encrypted = f.read()
    except OSError as error:
        if isinstance(error, FileNotFoundError) and not os.path.lexists(_CONFIG_FILE):
            return {}
        raise RuntimeError('Could not read config.enc. Restore access and restart GAPS.') from None

    if _fernet is not None:
        try:
            return _decode_config(_fernet.decrypt(encrypted))
        except InvalidToken:
            pass

    if _allow_legacy_migration:
        try:
            data = _decode_config(_legacy_fernet.decrypt(encrypted))
        except InvalidToken:
            pass
        else:
            _encrypt_and_write(data)
            logger.info('Migrated config.enc from the legacy machine-bound key.')
            return data

    raise RuntimeError('GAPS cannot decrypt config.enc. Restore the correct configuration key and restart GAPS.')


def _encrypt_and_write(data: dict) -> None:
    """Encrypt and atomically write the full config dict to disk (no caching)."""
    global _fernet
    _ensure_dir()
    plaintext = json.dumps(data).encode()
    if _fernet is None:
        key = Fernet.generate_key()
        _write_keyfile(key)
        _fernet = Fernet(key)
        logger.info('Generated new config encryption key at %s', _KEY_FILE)
    encrypted = _fernet.encrypt(plaintext)
    tmp = _CONFIG_FILE + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(encrypted)
    # Restrict to owner-only read/write so other users on a shared host
    # (or other containers on a shared volume) can't read the encrypted blob.
    # Set on the temp file before the rename so the destination never exists
    # with looser permissions.
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        # Windows has a limited chmod; best-effort — encryption still protects contents.
        pass
    os.replace(tmp, _CONFIG_FILE)


def _load_cached_config() -> dict:
    """Initialize the cache while holding _cache_lock. Errors leave it uninitialized."""
    global _cache
    if _cache is None:
        _cache = _read_and_decrypt()
        _episode_views.clear()
        remember_configured_secrets(_cache)
    return _cache


def exclusion_token():
    with _cache_lock:
        return _load_cached_config().get(exclusion_store.MARKER)


_EPISODE_KEY = 'tv_completeness_exclusions'
_episode_views = {}


class EpisodeRules(Mapping):
    """Read-only view of flat episode rules for a single server."""

    def __init__(self, data):
        self._data = data

    def __getitem__(self, key):
        return MappingProxyType(self._data[key])

    def __contains__(self, key):
        return key in self._data

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    @cached_property
    def fingerprint(self):
        digest = hashlib.sha256()
        for batch in movie_store.batches(self._data.items()):
            digest.update(json.dumps(batch).encode())
        return digest.hexdigest()


def episode_rules(scope):
    with _cache_lock:
        config = _load_cached_config()
        token = config.get(exclusion_store.MARKER)
        if token:
            if scope not in _episode_views:
                with exclusion_store.connection(token) as db:
                    _episode_views[scope] = EpisodeRules(exclusion_store.read(db, 'episodes/' + scope, {}))
            return _episode_views[scope]
        data = config.get(_EPISODE_KEY, {}).get(scope)
        if not data:
            return EpisodeRules({})
        view = _episode_views.get(scope)
        if view is None or view._data is not data:
            view = _episode_views[scope] = EpisodeRules(data)
        return view


def update_episode_rule(scope, previous, key, value):
    """Copy only the changed dictionary path, then publish after a successful save."""
    global _cache
    with _WRITE_LOCK, _cache_lock:
        config = _load_cached_config()
        token = config.get(exclusion_store.MARKER)
        if token:
            if previous is not _episode_views.get(scope):
                return False
            updated = previous._data.copy()
            if value is None:
                updated.pop(key, None)
            else:
                updated[key] = copy.deepcopy(value)
            with exclusion_store.connection(token) as db:
                exclusion_store.write(db, 'episodes/' + scope, updated)
            _episode_views[scope] = EpisodeRules(updated)
            return True
        servers = config.get(_EPISODE_KEY, {})
        rules = servers.get(scope, {})
        if rules is not previous._data and rules != previous._data:
            return False
        updated = rules.copy()
        if value is None:
            updated.pop(key, None)
        else:
            updated[key] = copy.deepcopy(value)
        data = {**config, _EPISODE_KEY: {**servers, scope: updated}}
        _encrypt_and_write(data)
        _cache = data
        _episode_views.pop(scope, None)
        return True


def load() -> dict:
    """Return a mutable copy of the decrypted config."""
    with _cache_lock:
        cached = _load_cached_config()
    return copy.deepcopy(cached)


def save(data: dict) -> None:
    """Encrypt and save the full config dict to disk via atomic rename, then
    refresh the in-memory cache.

    The temp-file + os.replace dance means a concurrent reader either sees
    the pre-save file or the post-save file, never a half-written blob.
    """
    global _cache
    with _cache_lock:
        _load_cached_config()  # A direct save must also verify any existing file.
        _encrypt_and_write(data)
        _cache = copy.deepcopy(data)
        _episode_views.clear()
        remember_configured_secrets(data)


# Large, non-secret blobs (scan results + history) live in their own plaintext
# sidecar JSON files instead of inside the encrypted config, so that:
#   * routine put('preferences') / get() don't re-encrypt and deep-copy MBs of
#     gap data on every settings read/write, and
#   * config.enc stays small (just credentials + settings).
# These hold only titles / ids / library names — no secrets — matching the
# existing plaintext tmdb_cache.json / tmdb_external_ids.json sidecars (and
# written 0600 like config.enc). Installs predating the split migrate
# transparently on first access (see _sidecar_get).
_SIDECAR_KEYS = {
    'last_scan', 'last_tv_scan', 'last_tv_scan_tvdb', 'last_tv_scan_tmdb',
    'scan_history', 'tv_completeness_results', 'audio_scan_profiles',
}
_SCOPED_SCAN_KEYS = {'last_scan', 'last_tv_scan', 'last_tv_scan_tvdb', 'last_tv_scan_tmdb',
                     'scan_history', 'schedule_run_history', 'schedule_last_run',
                     'ignored_movies', 'ignored_shows', 'ignored_tmdb_shows'}
_SCOPED_SIDECAR = re.compile(r'(?:last_scan|last_tv_scan(?:_tvdb|_tmdb)?|scan_history|schedule_run_history|tv_completeness_results)_[0-9a-f]{64}')


def _scoped_key(key):
    scope = scan_scope.get()
    return f'{key}_{scope}' if scope and key in _SCOPED_SCAN_KEYS else key


def _is_sidecar(key: str) -> bool:
    return (key in _SIDECAR_KEYS or _SCOPED_SIDECAR.fullmatch(key) is not None
            or re.fullmatch(r'audio_scan_result_[0-9a-f]{32}', key) is not None)


def _sidecar_path(key: str) -> str:
    return os.path.join(_DATA_DIR, f'{key}.json')


def _sidecar_write(key: str, value) -> None:
    """Atomically write a sidecar value as plaintext JSON (owner-only perms)."""
    _ensure_dir()
    path = _sidecar_path(key)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # best-effort on Windows
        os.replace(tmp, path)
    except Exception as e:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove temporary sidecar %s", tmp)
        logger.warning("Failed to write sidecar %s: %s", path, e)
        raise


def _strip_encrypted_key(key: str) -> None:
    """Drop a key from the encrypted blob — used to migrate a sidecar key out of
    config.enc on installs that predate the split."""
    with _WRITE_LOCK:
        data = load()
        if key in data:
            data.pop(key, None)
            save(data)


def _sidecar_get(key: str, default):
    path = _sidecar_path(key)
    if os.path.isfile(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to read sidecar %s: %s", path, e)
            return default
    # No sidecar yet — migrate a legacy value still embedded in config.enc.
    legacy = load().get(key)
    if legacy is not None:
        try:
            _sidecar_write(key, legacy)
            _strip_encrypted_key(key)
        except OSError as e:
            # Keep the original until the new file has been saved successfully.
            logger.warning("Could not finish migrating '%s': %s", key, e)
            return legacy
        logger.info("Migrated '%s' out of config.enc into %s", key, path)
        return legacy
    return default


def _scan_document(key):
    return re.fullmatch(r'(?:last_scan|last_tv_scan(?:_tvdb|_tmdb)?|scan_history)(?:_[0-9a-f]{64})?'
                        r'|tv_completeness_results_[0-9a-f]{64}', key)


def _legacy_documents(root):
    """Classify only regular result files. Shared fallbacks need all their consumers."""
    for path in root.glob('*.json'):
        if path.is_symlink() or not path.is_file() or path.suffix != '.json':
            continue
        key = path.stem
        if re.fullmatch('last_tv_scan(?:_[a-f0-9]{64})?', key):
            yield path, 'shared_tv'
        elif _scan_document(key):
            yield path, 'history' if key.startswith('scan_history') else 'result'
        elif re.fullmatch('audio_scan_result_[a-f0-9]{32}', key):
            yield path, 'audio'
        elif key == 'tv_completeness_results':
            yield path, 'shared_episodes'


def _catalog(key):
    return Catalog(_DATA_DIR, 'history' if key.startswith('scan_history') else 'results')


def _verified_result(key, expected=None):
    """Only retire the previous format after both catalogs and their rows are readable."""
    raw = (_catalog(key).verify() or {}).get(key)
    if not raw:
        return False
    data = movie_store.decode(_DATA_DIR, key, raw)
    if expected is not None and data != expected:
        return False
    if key.startswith('scan_history'):
        if not isinstance(raw, list) or len(raw) != len(data) or not movie_store.has_rows(data):
            return False
    else:
        field = 'shows' if key.startswith('tv_completeness_results') else 'gaps'
        if not isinstance(data, dict) or not isinstance(data.get(field), movie_store.Rows):
            return False
        if key.startswith(('last_tv_scan_tmdb', 'last_tv_scan_tvdb')) and data.get('provider') != key.split('_')[3]:
            return False

    def verify(rows):
        if isinstance(rows, movie_store.Rows):
            if rows.path.is_symlink():
                raise OSError('Unexpected scan link')
            for _ in rows:
                pass

    movie_store._map_arrays(data, verify)
    return True


def _source_version(path):
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _retire_json(key, kind, *, version=None, expected=None, replaced=None):
    path = Path(_sidecar_path(key))
    try:
        if path.is_symlink() or not path.is_file():
            return
        # A scan may finish during the updater's health check, before the
        # next startup has a chance to reconcile legacy files.
        if (path.parent / exclusion_store.RECEIPT).exists() or not exclusion_store.upgrade_confirmed():
            return
        if kind == 'shared_tv' and not _verified_result(key):
            # Without reading the old, potentially huge gaps array we cannot
            # tell which provider it belongs to. Protect both fallback paths.
            suffix = key[len('last_tv_scan'):]
            keys = ['last_tv_scan_' + provider + suffix for provider in ('tvdb', 'tmdb')]
            ready = all(_verified_result(k) for k in keys)
        elif kind == 'shared_episodes':
            # At startup every scope was just reconciled. A later live scan
            # only replaces one server and must not retire another's changes.
            if replaced is not None:
                version = _source_version(path)
                for scope, result in movie_store.legacy_episodes(path):
                    scoped = key + '_' + scope
                    if scoped == replaced and not result.get('completedAt'):
                        # The scan that just finished supersedes its own
                        # undated fallback. Other servers still need proof.
                        continue
                    if not _reconcile_result(scoped, result, _manifest(scoped), 'completedAt', publish=False):
                        return
            scopes = movie_store.episode_scopes(path)
            with closing(scopes):
                ready = False
                for scope in scopes:
                    if not re.fullmatch('[a-f0-9]{64}', scope) or not _verified_result(key + '_' + scope):
                        return
                    ready = True
        else:
            ready = _verified_result(key, expected)
        if ready:
            size = path.stat().st_size
            if version is not None and version != _source_version(path):
                logger.warning('Keeping changed legacy %s JSON for %s', kind, key)
                return
            path.unlink()
            logger.info('Retired verified legacy %s result %s (%d bytes)', kind, key, size)
        else:
            logger.info('Retaining %s result %s until all replacements are verified (%d bytes)',
                        kind, key, path.stat().st_size)
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError):
        logger.warning('Legacy result cleanup deferred for %s', key, exc_info=True)


def _retire_result(key):
    _retire_json(key, 'result')
    if key.startswith('tv_completeness_results_'):
        _retire_json('tv_completeness_results', 'shared_episodes', replaced=key)
    elif key.startswith(('last_tv_scan_tvdb', 'last_tv_scan_tmdb')):
        _retire_json('last_tv_scan' + key[len('last_tv_scan_tmdb'):], 'shared_tv')


def _reconcile_result(key, result, saved, field, *, publish=True):
    """Only a strictly later completed scan can replace an existing result."""
    if saved is not None:
        if not saved:
            return False  # Durable tombstone.
        if not result.get(field) and not saved.get(field):
            return True  # Preserve the original untimed fallback policy.
        if not result.get(field) or not saved.get(field):
            return False
        before = datetime.fromisoformat(saved[field])
        after = datetime.fromisoformat(result[field])
        if after == before:
            return result == saved
        if after < before:
            return True
    if not publish:
        return False
    movie_store.publish(_DATA_DIR, key, result, _publish_manifest)
    return _manifest(key) == result


def _import_fallback(path, kind):
    """Keep global results global. A scoped scan does not establish their owner."""
    key = path.stem
    if kind == 'shared_episodes':
        # Validate the whole map before publishing even its first server.
        for _ in movie_store.legacy_episodes(path):
            pass
        complete = True
        for scope, result in movie_store.legacy_episodes(path):
            scoped = key + '_' + scope
            if not _reconcile_result(scoped, result, _manifest(scoped), 'completedAt'):
                complete = False
        return complete

    saved = _manifest(key)
    if key != 'last_scan' and kind != 'shared_tv':
        # Scoped JSON remains readable in place until the first SQLite scan.
        if saved is None or not saved.get('completed_at'):
            return bool(saved)
    result = movie_store.read_legacy_result(path, ('gaps', 'owned_keys'))
    if not isinstance(result.get('gaps'), movie_store.Rows):
        return False
    if key.startswith(('last_tv_scan_tmdb', 'last_tv_scan_tvdb')) and result.get('provider') != key.split('_')[3]:
        return False
    return _reconcile_result(key, result, saved, 'completed_at')


def _publish_manifest(key, value):
    name = key.removesuffix('.v1')
    _catalog(name).write({name: value})


def _manifest(key):
    saved = _catalog(key).read(key)
    if saved and key in saved:
        return movie_store.decode(_DATA_DIR, key, saved[key])
    history = key.startswith('scan_history')
    damaged = False
    for suffix in ('.v1', '.v1.mirror'):
        path = Path(_sidecar_path(key + suffix))
        if path.is_symlink():
            raise OSError('Unexpected scan manifest link')
        try:
            with path.open(encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, list if history else dict):
                raise ValueError('Unexpected scan manifest')
        except FileNotFoundError:
            continue
        except ValueError:
            damaged = True
            logger.warning('Isolating unreadable scan manifest %s', path.name)
            path.rename(path.with_name(path.name + '.' + uuid.uuid4().hex + '.damaged'))
            continue
        decoded = movie_store.decode(_DATA_DIR, key, data)
        try:
            _publish_manifest(key + '.v1', data)
        except OSError:
            logger.warning('Deferring manifest migration for %s', key)
        return decoded
    if damaged:
        # Keep a durable tombstone. Never silently resurrect a stale JSON scan.
        empty = [] if history else {}
        _publish_manifest(key + '.v1', empty)
        return empty
    return None


def cache_path(name):
    """Move an idle cache atomically. Keep a database with live journals in place."""
    root = Path(data_dir()).resolve()
    source = root / name
    target = root / 'cache' / name
    try:
        target.parent.mkdir(exist_ok=True, mode=0o700)
        if source.exists() and not target.exists():
            if any(Path(str(source) + ext).exists() for ext in ('-journal', '-wal', '-shm')):
                return str(source)
            source.rename(target)
        if target.is_file():
            try:
                with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as db:
                    db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
            except sqlite3.DatabaseError as error:
                if getattr(error, 'sqlite_errorcode', 0) & 255 in (11, 26):  # CORRUPT, NOTADB
                    suffix = '.' + uuid.uuid4().hex + '.damaged'
                    for ext in ('-journal', '-wal', '-shm', ''):
                        part = Path(str(target) + ext)
                        if part.exists():
                            part.rename(Path(str(target) + suffix + ext))
                    logger.warning('Isolated damaged cache %s', name)
    except OSError:
        logger.warning('Cache relocation deferred for %s', name)
        return str(source)
    return str(target)


def _relocate_scans(root):
    for path in root.glob('*.sqlite3'):
        key, _, tail = path.name.partition('.')
        if not _scan_document(key) or not re.fullmatch(r'[a-f0-9]{32}\.sqlite3', tail):
            continue
        target = movie_store._folder(root, key) / path.name
        try:
            if not target.exists() and not path.is_symlink():
                target.parent.mkdir(exist_ok=True, mode=0o700)
                path.rename(target)
        except OSError:
            logger.warning('Keeping previous scan path for %s', key)


def compress_archives():
    if (Path(_DATA_DIR) / 'history').is_dir():
        threading.Thread(target=movie_store.compress_existing, args=(_DATA_DIR, _SIDECAR_LOCK),
                         name='gaps-history-compression', daemon=True).start()


def recover_storage():
    # Verify the original profiles before Audio imports add new snapshot ids.
    # Otherwise a previously migrated exclusion store would route the updated
    # profiles straight to SQLite and leave an unmatched JSON file behind.
    allow_cleanup = False
    try:
        exclusion_store.migrate()
        # The deployed updater only backs up the unscoped history. Its
        # restore also resets config.enc, so the existing migration receipt
        # protects both first boot and a retry after rollback.
        allow_cleanup = (not (Path(_DATA_DIR) / exclusion_store.RECEIPT).exists()
                         and exclusion_store.upgrade_confirmed())
    except (OSError, ValueError, sqlite3.Error):
        logger.warning('Exclusion migration deferred. Check the data volume.', exc_info=True)
    try:
        recover_scans(allow_cleanup=allow_cleanup)
    except (OSError, ValueError, sqlite3.Error):
        logger.warning('Scan recovery deferred', exc_info=True)


def _recover_history(root, source, allow_cleanup):
    from app.services import scan_history

    key = source.stem
    version = _source_version(source)
    saved = _manifest(key)
    if saved is not None:
        # A tombstone or skipped snapshot is not a complete history.
        raw = (_catalog(key).verify() or {}).get(key)
        if not saved or not isinstance(raw, list) or len(raw) != len(saved):
            return
    merged, conflict = scan_history.merge_legacy(saved or [], movie_store.legacy_history(source))
    if not movie_store.has_rows(merged):
        return
    if merged != saved:
        movie_store.publish(root, key, merged, _publish_manifest)
    if conflict:
        logger.warning('Keeping conflicting historical JSON for %s', key)
    elif allow_cleanup:
        _retire_json(key, 'history', version=version, expected=merged)


def recover_scans(*, allow_cleanup=True):
    """Called before scheduling, with no active scans in the application worker."""
    from app.services import audio_store
    root = Path(_DATA_DIR)
    if not root.is_dir():
        return
    with _SIDECAR_LOCK:
        published = set()
        for section in ('results', 'history'):
            published.update(Catalog(root, section).verify(startup=True) or {})
        movie_store.recover_first_publications(root, _scan_document, published)
        _relocate_scans(root)
        for path in root.glob('*.json.tmp'):
            key = path.name[:-9].removesuffix('.mirror').removesuffix('.v1')
            if _scan_document(key) or _is_sidecar(key):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning('Cannot clean incomplete scan document %s', path.name)
        # A rolled-back build can append to JSON after SQLite was published.
        for source, kind in _legacy_documents(root):
            if kind != 'history':
                continue
            key = source.stem
            try:
                _recover_history(root, source, allow_cleanup)
            except movie_store.InvalidHistory:
                source.rename(source.with_name(source.name + '.' + uuid.uuid4().hex + '.damaged'))
                logger.warning('Isolated malformed historical JSON for %s', key)
            except (OSError, sqlite3.Error, ValueError, TypeError):
                logger.warning('History import deferred for %s', key, exc_info=True)
        legacy = {p.name.removesuffix(suffix) for suffix in ('.v1.json', '.v1.mirror.json')
                  for p in root.glob('*' + suffix) if not p.is_symlink()}
        for key in published | legacy:
            if not _scan_document(key):
                continue
            try:
                data = _manifest(key)
                if data:
                    movie_store.reclaim(root, key, data)
                if key in legacy and (_verified_result(key) or (
                        data in ([], {}) and (_catalog(key).verify() or {}).get(key) == data)):
                    for suffix in ('.v1.mirror', '.v1'):
                        path = Path(_sidecar_path(key + suffix))
                        if not path.is_symlink():
                            path.unlink(missing_ok=True)
            except movie_store.InvalidSnapshot:
                # A rescan must be able to publish even if the last result was lost.
                for suffix in ('.v1', '.v1.mirror'):
                    broken = Path(_sidecar_path(key + suffix))
                    if broken.exists():
                        broken.rename(broken.with_name(broken.name + '.' + uuid.uuid4().hex + '.damaged'))
                _publish_manifest(key + '.v1', {})
            except (OSError, ValueError):
                logger.warning('Cannot recover %s at startup', key, exc_info=True)
        for source, kind in _legacy_documents(root):
            if kind not in ('audio', 'history'):
                try:
                    version = _source_version(source)
                    ready = _import_fallback(source, kind)
                except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError):
                    logger.warning('Keeping legacy result %s for retry', source.name, exc_info=True)
                    continue
                if ready and allow_cleanup:
                    _retire_json(source.stem, kind, version=version)
    audio_store.recover()
    audio_store.migrate_shared()
    profiles = get('audio_scan_profiles', {}) if (
        (root / 'audio_scan_profiles.json').is_file() or Catalog(root, 'audio').read() is not None
    ) else {}
    if isinstance(profiles, dict):
        for pid, profile in profiles.items():
            if (isinstance(profile, dict) and profile.get('id') == pid and profile.get('scope')
                    and re.fullmatch('[a-f0-9]{32}', pid)):
                if not profile.get('snapshot'):
                    audio_store.import_legacy_result(profile, profiles)
                audio_store.purge(profile['scope'], pid, profile.get('snapshot'))


def get(key: str, default=None):
    key = _scoped_key(key)
    if exclusion_store.IGNORED.fullmatch(key) and (token := exclusion_token()):
        with exclusion_store.connection(token) as db:
            return exclusion_store.read(db, key, default)
    if _is_sidecar(key):
        with _SIDECAR_LOCK:
            if key == exclusion_store.AUDIO:
                token = exclusion_token()
                if not token and (os.path.isfile(_sidecar_path(key)) or key in load()):
                    # The catalog may be from a rolled-back or unfinished import.
                    return _sidecar_get(key, default)
                profiles = Catalog(_DATA_DIR, 'audio').read()
                if profiles is not None:
                    return exclusion_store.profiles_with_rules(token, profiles) if token else profiles
            if _scan_document(key):
                saved = _manifest(key)
                if saved is not None:
                    return saved
            path = _sidecar_path(key)
            if (key == 'scan_history' or key.startswith('scan_history_')) and os.path.isfile(path):
                return movie_store.import_history(_DATA_DIR, key, path, _publish_manifest)
            value = _sidecar_get(key, default)
            if key == exclusion_store.AUDIO and (token := exclusion_token()):
                return exclusion_store.profiles_with_rules(token, value)
            return value
    # The published cache is replaced, never edited in place. Copy only the
    # requested setting, even when other settings contain many episode rules.
    with _cache_lock:
        data = _load_cached_config()
    return copy.deepcopy(data[key]) if key in data else default


def put(key: str, value) -> None:
    key = _scoped_key(key)
    if exclusion_store.IGNORED.fullmatch(key) and (token := exclusion_token()):
        with exclusion_store.connection(token) as db:
            exclusion_store.write(db, key, value)
        return
    if key == exclusion_store.AUDIO and (token := exclusion_token()):
        with _SIDECAR_LOCK:
            exclusion_store.save_profiles(token, value)
        return
    if _is_sidecar(key):
        with _SIDECAR_LOCK:
            if _scan_document(key) and (
                movie_store.has_rows(value) or os.path.isfile(_sidecar_path(key + '.v1'))
                or os.path.isfile(_sidecar_path(key + '.v1.mirror')) or _catalog(key).read(key)
            ):
                _ensure_dir()
                movie_store.publish(_DATA_DIR, key, value, _publish_manifest)
                if not key.startswith('scan_history'):
                    _retire_result(key)
            else:
                _sidecar_write(key, value)
        return
    with _WRITE_LOCK:
        data = load()
        data[key] = value
        save(data)


def remove(key: str) -> None:
    key = _scoped_key(key)
    if exclusion_store.IGNORED.fullmatch(key) and (token := exclusion_token()):
        with exclusion_store.connection(token) as db:
            exclusion_store.write(db, key, None)
        return
    if _is_sidecar(key):
        with _SIDECAR_LOCK:
            if key == exclusion_store.AUDIO and Catalog(_DATA_DIR, 'audio').read() is not None:
                Catalog(_DATA_DIR, 'audio').write({}, replace=True)
            try:
                os.remove(_sidecar_path(key))
            except FileNotFoundError:
                pass
            if _scan_document(key):
                try:
                    os.remove(_sidecar_path(key + '.v1'))
                except FileNotFoundError:
                    pass
                Path(_sidecar_path(key + '.v1.mirror')).unlink(missing_ok=True)
                if _catalog(key).read(key):
                    _catalog(key).write({key: None})
                movie_store.purge(_DATA_DIR, key)
            _strip_encrypted_key(key)  # also clear any pre-migration copy
        return
    with _WRITE_LOCK:
        data = load()
        data.pop(key, None)
        save(data)
