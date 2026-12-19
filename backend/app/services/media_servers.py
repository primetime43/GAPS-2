"""Single source of truth for mapping a `source` name to its media-server service.

Both request handlers (via `current_app`) and the scheduler (via its stored app
reference) resolve the Plex/Jellyfin/Emby service through here, so adding a new
server type is a one-line change instead of editing every blueprint.
"""

import hashlib
from contextvars import ContextVar

scan_scope = ContextVar('scan_scope', default=None)
DISCONNECTED_SCAN_SCOPE = '0' * 64


def _server_identity(source, active):
    url = (active.get('serverUrl') or active.get('server_url') or '').rstrip('/')
    return f"{source}\n{active['server']}\n{url}"


def server_scope(source, active, media=None):
    key = active.get('token') if source == 'plex' else getattr(media, '_api_key', None)
    identity = _server_identity(source, active)
    if isinstance(key, str) and key:
        identity += '\n' + key
    return hashlib.sha256(identity.encode()).hexdigest()


def legacy_server_scope(source, active):
    """Identity used before audio profiles were tied to account credentials."""
    return hashlib.sha256(_server_identity(source, active).encode()).hexdigest()


def active_scan_scope(app, source=None):
    sources = ('plex', 'jellyfin', 'emby')
    for name in ((source if source in sources else 'plex',) if source else sources):
        service = getattr(app, f'{name}_service', None)
        active = service.get_active_server() if service is not None else None
        if isinstance(active, dict) and active.get('server'):
            return server_scope(name, active, service)
    return None


def media_service_for(app, source: str):
    """Return the media-server service on `app` for the given source name.

    `app` may be a real Flask app or `current_app` (a proxy) — both expose the
    `*_service` attributes. Unknown sources fall back to Plex.
    """
    if source == 'jellyfin':
        return app.jellyfin_service
    if source == 'emby':
        return app.emby_service
    return app.plex_service


def load_library_cache(service, names: list[str], media_type: str):
    """Load every selected library before deriving ownership; never use partial data."""
    cache_name = 'shows_cache' if media_type == 'tv' else 'movies_cache'
    fetch = service.get_shows if media_type == 'tv' else service.get_movies
    for name in dict.fromkeys(names):
        if name not in getattr(service, cache_name):
            _, error = fetch(name)
            if error:
                return None, f'Could not load library "{name}": {error}'
    return getattr(service, cache_name), None


def load_scan_library_cache(app, source, names, media_type):
    """Collect each fresh library directly from its fetch for this scan."""
    service = media_service_for(app, source)
    active = service.get_active_server()
    bound_scope = scan_scope.get()
    current_scope = active_scan_scope(app, source or 'plex')
    if bound_scope is not None and current_scope != bound_scope:
        return None, 'No active media connection for this scan.'

    fetch = service.get_show_inventory if media_type == 'tv' else service.get_movie_inventory
    inventory = {}
    for name in dict.fromkeys(names):
        library, error = fetch(name, refresh=True)
        if error or not library:
            return None, f'Could not load library "{name}": {error or "No inventory returned"}'
        inventory[name] = library

    if service.get_active_server() is not active or active_scan_scope(app, source or 'plex') != current_scope:
        return None, 'Media connection changed while loading scan libraries.'
    return inventory, None


def collect_tv_inventory(cache: dict, names: list[str], provider: str,
                         *, include_unidentified: bool = False) -> tuple[list[dict], set[int]]:
    """Merge TV scan seeds while retaining every library that supplied each seed."""
    id_field = 'tmdbId' if provider == 'tmdb' else 'tvdbId'
    shows = {}
    owned_ids = set()
    for name in dict.fromkeys(names):
        library = cache.get(name, {})
        owned_ids.update(library.get(f'{id_field}s', []))
        for show in library.get('shows', []):
            series_id = show.get(id_field)
            if isinstance(series_id, int):
                key = series_id
            elif include_unidentified:
                key = (show.get('name'), show.get('year'))
            else:
                continue
            seed = shows.setdefault(key, {**show, 'libraries': []})
            if name not in seed['libraries']:
                seed['libraries'].append(name)
    return list(shows.values()), owned_ids


def load_item_episodes(service, library_name, connection, timeout):
    """Load Emby/Jellyfin episode numbers without accessing any media paths."""
    libraries, error = service.fetch_libraries(connection=connection)
    if error:
        return None, 'Could not load media server libraries'
    library_id = next((lib['id'] for lib in libraries or [] if lib['title'] == library_name), None)
    if not library_id:
        return None, 'TV library not found'
    items, status = service._fetch_all_items(connection, {
        'ParentId': library_id, 'IncludeItemTypes': 'Episode', 'Recursive': 'true',
        'ExcludeLocationTypes': 'Virtual',
    }, timeout)
    if status is not None:
        return None, f'Could not load episodes (HTTP {status})'
    episodes = {}
    for item in items:
        if item.get('LocationType') == 'Virtual' or item.get('IsVirtualItem'):
            continue
        show_id = item.get('SeriesId')
        season = item.get('ParentIndexNumber')
        start = item.get('IndexNumber')
        if not show_id:
            return None, 'An episode did not have a series ID'
        if type(season) is not int or type(start) is not int:
            episodes[show_id] = None
            continue
        owned = episodes.setdefault(show_id, set())
        if owned is not None:
            end = item.get('IndexNumberEnd')
            end = max(start, end) if type(end) is int else start
            owned.update((season, number) for number in range(start, end + 1))
    return episodes, None
