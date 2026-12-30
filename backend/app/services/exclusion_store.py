"""Encrypted exclusion sets. Activate only after a verified, atomic import."""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from app.services import config_store as config
from app.services.metadata_store import Catalog

MARKER = 'exclusion_store_id'
IGNORED = re.compile(r'ignored_(?:movies|shows|tmdb_shows)(?:_[a-f0-9]{64})?')
AUDIO = 'audio_scan_profiles'


def audio_key(profile):
    return 'audio/' + profile['scope'] + '/' + profile['id']


@contextmanager
def connection(token, create=False):
    path = Path(config.data_dir()) / 'exclusions.sqlite3'
    uri = path.resolve().as_uri() + ('?mode=rwc' if create else '?mode=rw')
    db = sqlite3.connect(uri, uri=True)
    try:
        db.execute('PRAGMA cache_size=-512')
        with db:
            if create:
                os.chmod(path, 0o600)
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS identity(token PRIMARY KEY)')
                db.execute('CREATE TABLE IF NOT EXISTS rules(owner, part, data, PRIMARY KEY(owner,part)) WITHOUT ROWID')
                identity = db.execute('SELECT token FROM identity').fetchall()
                if identity and identity != [(token,)]:
                    raise ValueError('Unexpected exclusion database')
                db.execute('DELETE FROM rules')
                db.execute('DELETE FROM identity')
                db.execute('INSERT INTO identity VALUES (?)', (token,))
            elif db.execute('SELECT token FROM identity').fetchall() != [(token,)]:
                raise sqlite3.DatabaseError('Exclusion database identity mismatch')
            yield db
    finally:
        db.close()


def read(db, owner, default):
    result = None
    count = 0
    for part, data in db.execute('SELECT part,data FROM rules WHERE owner=? ORDER BY part', (owner,)):
        name, index, count, mapping, values = json.loads(config._fernet.decrypt(data))
        if (name, index) != (owner, part):
            raise sqlite3.DatabaseError('Invalid exclusion block')
        if result is None:
            result = {} if mapping else []
        if mapping:
            result.update(values)
        else:
            result.extend(values)
    if result is None:
        return default
    if len(result) != count:
        raise sqlite3.DatabaseError('Incomplete exclusion set')
    return result


def write(db, owner, values):
    if owner.startswith(('audio/', 'episodes/')):
        state = read(db, 'seen/' + owner, {})
        if state:
            old = read(db, owner, {})
            state['absent'] = {k: stamp for k, stamp in state['absent'].items()
                               if values and k in values and old.get(k) == values[k]}
            write(db, 'seen/' + owner, state)
    db.execute('DELETE FROM rules WHERE owner=?', (owner,))
    if values is None:
        return
    if not isinstance(values, (dict, list)):
        raise ValueError('Invalid exclusion set')
    mapping = isinstance(values, dict)
    items = values.items() if mapping else values
    for i, batch in enumerate(config.movie_store.batches(items, 256)):
        data = json.dumps([owner, i, len(values), mapping, batch], separators=(',', ':')).encode()
        db.execute('INSERT INTO rules VALUES (?,?,?)', (owner, i, config._fernet.encrypt(data)))


def migrate():
    """Called before workers start. An interrupted import has no activation marker."""
    with config._SIDECAR_LOCK, config._WRITE_LOCK:
        data = config.load()
        path = Path(config._sidecar_path(AUDIO))
        catalog = Catalog(config.data_dir(), 'audio')
        saved = catalog.verify(startup=True)
        if path.is_symlink():
            raise OSError('Unexpected Audio profile link')
        profiles = saved
        if profiles is None:
            profiles = json.loads(path.read_text(encoding='utf-8')) if path.exists() else data.get(AUDIO, {})
        if not isinstance(profiles, dict) or any(
                not isinstance(p, dict) or p.get('id') != pid or not p.get('scope')
                for pid, p in profiles.items()):
            raise ValueError('Invalid Audio profiles')
        token = data.get(MARKER)
        if not token:
            pending = 'pending_exclusion_import'
            token = data.get(pending)
            if not token:
                if (Path(config.data_dir()) / 'exclusions.sqlite3').exists():
                    raise ValueError('Unclaimed exclusion database')
                token = uuid4().hex
                config.save({**data, pending: token})
            data.pop(pending, None)
            with connection(token, create=True) as db:
                def transfer(owner, values):
                    write(db, owner, values)
                    if read(db, owner, values if not values else None) != values:
                        raise ValueError('Exclusion import mismatch')

                for key in list(data):
                    if IGNORED.fullmatch(key):
                        transfer(key, data.pop(key))
                for scope, rules in data.pop(config._EPISODE_KEY, {}).items():
                    transfer('episodes/' + scope, rules)
                for profile in profiles.values():
                    if profile.get('exclusions'):
                        owner = audio_key(profile)
                        transfer(owner, profile['exclusions'])
                        write(db, 'seen/' + owner, dict(absent={}, libraries=profile.get('libraries', [])))
            data[MARKER] = token
            config.save(data)
        with connection(token) as db:
            if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise sqlite3.DatabaseError('Damaged exclusion store')
            for profile in profiles.values():
                if profile.get('exclusions') and read(db, audio_key(profile), {}) != profile['exclusions']:
                    raise ValueError('Conflicting audio exclusions')
        if saved is None and (profiles or path.exists() or AUDIO in data):
            catalog.write(stripped(profiles), replace=True)
            saved = catalog.verify()
            if saved != stripped(profiles):
                raise OSError('Audio profile verification failed')
        if path.exists():
            original = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(original, dict) and all(isinstance(p, dict) for p in original.values()):
                if saved == stripped(original):
                    with connection(token) as db:
                        if all(not p.get('exclusions') or read(db, audio_key(p), {}) == p['exclusions']
                               for p in original.values()):
                            path.unlink()
        if AUDIO in data and isinstance(data[AUDIO], dict) and saved == stripped(data[AUDIO]):
            data.pop(AUDIO)
            config.save(data)


def stripped(profiles):
    return {pid: {k: v for k, v in p.items() if k != 'exclusions'} for pid, p in profiles.items()}


def profiles_with_rules(token, profiles):
    if profiles:
        with connection(token) as db:
            for profile in profiles.values():
                values = read(db, audio_key(profile), {})
                if profile.get('exclusions') and profile['exclusions'] != values:
                    raise ValueError('Unmigrated profile exclusions')
                profile['exclusions'] = values
    return profiles


def save_profiles(token, profiles):
    # A scan updates the profile pointer but must never rewrite equal rule sets.
    with connection(token) as db:
        for profile in profiles.values():
            owner = audio_key(profile)
            values = profile.get('exclusions', {})
            if values != read(db, owner, {}):
                write(db, owner, values)
                if values:
                    state = read(db, 'seen/' + owner, dict(absent={}))
                    state['libraries'] = sorted(set(state.get('libraries', [])) | set(profile.get('libraries', [])))
                    write(db, 'seen/' + owner, state)
    Catalog(config.data_dir(), 'audio').write(stripped(profiles), replace=True)
