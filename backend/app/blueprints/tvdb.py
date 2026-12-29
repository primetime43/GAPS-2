import logging
from flask import Blueprint, jsonify, request, current_app
from app.services import config_store, movie_pages
from app.services.media_servers import collect_tv_inventory, media_service_for, load_library_cache, load_scan_library_cache
from app.blueprints import ignored_helpers
from app.blueprints.scan_response import scan_response

logger = logging.getLogger(__name__)

tvdb_bp = Blueprint('tvdb', __name__)

_MASK = '••••••'


def _show_response(provider, gaps, **choices):
    result = dict(gaps=gaps or [], **choices)
    if request.args.get('paged') == 'true':
        result = movie_pages.open_results(result, single=True, series=provider)
    return jsonify(result)


def _get_service(source: str):
    """Get the appropriate media server service."""
    return media_service_for(current_app, source)


def _stored_secret(field: str) -> str:
    return (config_store.get('tvdb', {}) or {}).get(field, '')


def _provider() -> str:
    provider = (config_store.get('preferences', {}) or {}).get('tvMetadataProvider', 'tvdb')
    return provider if provider in ('tvdb', 'tmdb') else 'tvdb'


def _request_provider() -> str:
    data = request.get_json(silent=True) or {}
    provider = request.args.get('provider') or data.get('provider') or _provider()
    return provider if provider in ('tvdb', 'tmdb') else _provider()


@tvdb_bp.route('/config', methods=['GET'])
def get_config():
    cfg = current_app.tvdb_service.get_config()
    provider = _provider()
    cfg['provider'] = provider
    cfg['tvdb_enabled'] = cfg['enabled']
    cfg['tmdb_enabled'] = bool(current_app.tmdb_service.api_key)
    cfg['selected_enabled'] = cfg['tmdb_enabled'] if provider == 'tmdb' else cfg['tvdb_enabled']
    cfg['api_key'] = _MASK if cfg.get('api_key') else ''
    cfg['pin'] = _MASK if cfg.get('pin') else ''
    return jsonify(cfg)


@tvdb_bp.route('/config', methods=['POST'])
def save_config():
    data = request.get_json() or {}
    # Masked placeholder means "keep the stored value" so users can save other
    # fields without re-typing their key/PIN.
    for field in ('api_key', 'pin'):
        val = data.get(field, '')
        if val and set(val) == {'•'}:
            data[field] = _stored_secret(field)
    saved = current_app.tvdb_service.save_config(data)
    saved['api_key'] = _MASK if saved.get('api_key') else ''
    saved['pin'] = _MASK if saved.get('pin') else ''
    return jsonify(saved)


@tvdb_bp.route('/config', methods=['DELETE'])
def clear_config():
    current_app.tvdb_service.clear_config()
    return jsonify(message='TheTVDB config cleared')


@tvdb_bp.route('/test', methods=['POST'])
def test_connection():
    data = request.get_json() or {}
    api_key = data.get('api_key', '')
    pin = data.get('pin', '')
    if api_key and set(api_key) == {'•'}:
        api_key = _stored_secret('api_key')
    if pin and set(pin) == {'•'}:
        pin = _stored_secret('pin')

    ok, msg = current_app.tvdb_service.test_connection(api_key, pin)
    if ok:
        return jsonify(message=msg)
    return jsonify(error=msg), 400


@tvdb_bp.route('/show', methods=['GET'])
def get_gaps_for_show():
    """Find franchise gaps for a single show (click-through lookup)."""
    series_id = request.args.get('tvdbId', type=int)
    tmdb_id = request.args.get('tmdbId', type=int)
    library_name = request.args.get('libraryName', default='', type=str)
    library_names = request.args.getlist('libraryNames')
    source = request.args.get('source', default='plex', type=str)
    show_existing = request.args.get('showExisting', 'false').lower() == 'true'
    list_id = request.args.get('listId', type=int)

    provider = _request_provider()
    provider_id = tmdb_id if provider == 'tmdb' else series_id
    id_name = 'tmdbId' if provider == 'tmdb' else 'tvdbId'
    if not provider_id or provider_id < 1:
        return jsonify(error=f'A positive {id_name} is required'), 400
    if 'listId' in request.args and (list_id is None or list_id < 1):
        return jsonify(error='listId must be a positive integer'), 400
    if provider == 'tvdb' and not current_app.tvdb_service.is_configured:
        return jsonify(error='No TheTVDB API key configured'), 400

    if provider == 'tmdb':
        tmdb = current_app.tmdb_service
        if not tmdb.api_key:
            return jsonify(error='No TMDB API key configured'), 400
        service = _get_service(source)
        names = library_names if library_names else ([library_name] if library_name else [])
        cache, error = load_library_cache(service, names, 'tv')
        if error:
            return jsonify(error=error), 502
        owned_ids = set()
        owned_title_year = set()
        source_name = None
        source_libraries = []
        for name in names:
            library = cache.get(name, {})
            owned_ids.update(library.get('tmdbIds', []))
            seed = next((show for show in library.get('shows', []) if show.get('tmdbId') == provider_id), None)
            if seed:
                source_name = source_name or seed.get('name')
                source_libraries.append(name)
            owned_title_year.update(
                f"{(show.get('name') or '').strip().lower()}|{show.get('year') or ''}"
                for show in library.get('shows', [])
            )
        gaps, error = tmdb.find_similar_shows(
            tmdb.api_key, provider_id, owned_ids, owned_title_year, pages=3,
        )
        if error:
            return jsonify(error=error), 502
        for gap in gaps or []:
            gap['recommendationSource'] = source_name
            gap['franchiseName'] = ''
            gap['libraries'] = source_libraries
        return _show_response('tmdb', gaps, hasOfficialList=True, customLists=[])

    choices, error = current_app.tvdb_service.get_lists_for_show(series_id)
    if error:
        return jsonify(error=error), 502
    if list_id is not None and not any(lst['id'] == list_id for lst in choices['customLists']):
        return jsonify(error='Choose one of the available custom lists for this show'), 400

    service = _get_service(source)
    names = library_names if library_names else ([library_name] if library_name else [])
    cache, error = load_library_cache(service, names, 'tv')
    if error:
        return jsonify(error=error), 502
    owned_ids: set[int] = set()
    for name in names:
        owned_ids.update(cache.get(name, {}).get('tvdbIds', []))

    kwargs = {'list_id': list_id} if list_id is not None else {}
    gaps, error = current_app.tvdb_service.find_gaps_for_show(series_id, owned_ids, show_existing, **kwargs)
    if error:
        return jsonify(error=error), 500
    source_libraries = [name for name in names if series_id in cache.get(name, {}).get('tvdbIds', [])]
    for gap in gaps:
        gap['libraries'] = source_libraries
    return _show_response('tvdb', gaps, **choices)


@tvdb_bp.route('/scan', methods=['POST'])
def scan_tv_gaps():
    """Start a TV franchise gap scan in the background."""
    data = request.get_json() or {}
    library_name = data.get('libraryName', '')
    library_names = data.get('libraryNames', [])
    source = data.get('source', 'plex')
    show_existing = data.get('showExisting', False)
    fresh_scan = data.get('freshScan', False)

    names = library_names if library_names else ([library_name] if library_name else [])
    if not names:
        return jsonify(error='libraryName or libraryNames is required'), 400

    provider = _request_provider()
    tvdb = current_app.tvdb_service
    scan_service = current_app.tmdb_service if provider == 'tmdb' else tvdb
    if provider == 'tmdb' and not scan_service.api_key:
        return jsonify(error='No TMDB API key configured'), 400
    if provider == 'tvdb' and not tvdb.is_configured:
        return jsonify(error='No TheTVDB API key configured'), 400

    progress = scan_service.tv_scan_progress if provider == 'tmdb' else tvdb.scan_progress
    if progress.get('status') == 'scanning':
        return jsonify(error='A scan is already in progress'), 409

    if fresh_scan and provider == 'tvdb':
        tvdb.clear_cache()
    cache, error = load_scan_library_cache(current_app, source, names, 'tv')
    if error:
        return jsonify(error=error), 502
    owned_shows, owned_ids = collect_tv_inventory(cache, names, provider)

    if not owned_ids and any(cache.get(name, {}).get('shows') for name in names):
        return jsonify(
            error=f'No TV shows with {"TMDB" if provider == "tmdb" else "TheTVDB"} IDs found in the selected libraries.'
        ), 400

    if provider == 'tmdb':
        scan_service.start_tv_scan(
            owned_shows=owned_shows, owned_tmdb_ids=owned_ids,
            show_existing=show_existing, library_names=names,
        )
    else:
        tvdb.start_scan(
            owned_shows=owned_shows, owned_series_ids=owned_ids,
            show_existing=show_existing, library_names=names,
        )
    return jsonify(status='started', total_owned=len(owned_ids), provider=provider)


@tvdb_bp.route('/scan/progress', methods=['GET'])
def scan_progress():
    provider = _request_provider()
    completed = request.args.get('completed') == 'true'
    if provider == 'tmdb':
        service = current_app.tmdb_service
        progress = service.last_completed_tv_scan if completed else service.tv_scan_progress
    else:
        service = current_app.tvdb_service
        progress = service.last_completed_scan if completed else service.scan_progress
    if request.args.get('summary') == 'true':
        progress = {key: value for key, value in progress.items() if key != 'gaps'}
        progress['provider'] = provider
    elif request.args.get('paged') == 'true' and progress.get('status') == 'done':
        progress = movie_pages.open_results(progress, series=provider)
    return scan_response(progress)


@tvdb_bp.route('/scan/cancel', methods=['POST'])
def cancel_scan():
    cancelled = (current_app.tmdb_service.cancel_tv_scan() if _request_provider() == 'tmdb'
                 else current_app.tvdb_service.cancel_scan())
    return jsonify(cancelled=cancelled)


@tvdb_bp.route('/ignored', methods=['GET'])
def get_ignored():
    """Return the list of ignored TheTVDB series IDs."""
    key = 'ignored_tmdb_shows' if _request_provider() == 'tmdb' else 'ignored_shows'
    return ignored_helpers.get_ignored(key)


@tvdb_bp.route('/ignored', methods=['POST'])
def add_ignored():
    """Add one or more shows to the ignored list."""
    if _request_provider() == 'tmdb':
        return ignored_helpers.add_ignored('ignored_tmdb_shows', 'tmdbId', 'tmdbIds')
    return ignored_helpers.add_ignored('ignored_shows', 'tvdbId', 'tvdbIds')


@tvdb_bp.route('/ignored', methods=['DELETE'])
def remove_ignored():
    """Remove one or more shows from the ignored list."""
    if _request_provider() == 'tmdb':
        return ignored_helpers.remove_ignored('ignored_tmdb_shows', 'tmdbId', 'tmdbIds')
    return ignored_helpers.remove_ignored('ignored_shows', 'tvdbId', 'tvdbIds')
