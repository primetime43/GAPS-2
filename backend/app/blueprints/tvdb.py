import logging
from flask import Blueprint, jsonify, request, current_app
from app.services import config_store
from app.services.media_servers import media_service_for, load_library_cache
from app.blueprints import ignored_helpers

logger = logging.getLogger(__name__)

tvdb_bp = Blueprint('tvdb', __name__)

_MASK = '••••••'


def _get_service(source: str):
    """Get the appropriate media server service."""
    return media_service_for(current_app, source)


def _stored_secret(field: str) -> str:
    return (config_store.get('tvdb', {}) or {}).get(field, '')


@tvdb_bp.route('/config', methods=['GET'])
def get_config():
    cfg = current_app.tvdb_service.get_config()
    # Reveal the real secrets only when the UI explicitly asks (via the Show
    # button); otherwise echo masked placeholders so casual reads don't leak them.
    reveal = request.args.get('reveal', 'false').lower() == 'true'
    if not reveal:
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
    library_name = request.args.get('libraryName', default='', type=str)
    library_names = request.args.getlist('libraryNames')
    source = request.args.get('source', default='plex', type=str)
    show_existing = request.args.get('showExisting', 'false').lower() == 'true'
    list_id = request.args.get('listId', type=int)

    if not series_id or series_id < 1:
        return jsonify(error='A positive tvdbId is required'), 400
    if 'listId' in request.args and (list_id is None or list_id < 1):
        return jsonify(error='listId must be a positive integer'), 400
    if not current_app.tvdb_service.is_configured:
        return jsonify(error='No TheTVDB API key configured'), 400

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
    return jsonify(gaps=gaps, **choices)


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

    tvdb = current_app.tvdb_service
    if not tvdb.is_configured:
        return jsonify(error='No TheTVDB API key configured'), 400

    if tvdb.scan_progress.get('status') == 'scanning':
        return jsonify(error='A scan is already in progress'), 409

    service = _get_service(source)

    if fresh_scan:
        tvdb.clear_cache()
    cache, error = load_library_cache(service, names, 'tv', refresh=True)
    if error:
        return jsonify(error=error), 502
    owned_shows: list[dict] = []
    owned_ids: set[int] = set()
    seen: set[int] = set()
    for name in names:
        data_for_lib = cache.get(name, {})
        for show in data_for_lib.get('shows', []):
            sid = show.get('tvdbId')
            if isinstance(sid, int) and sid not in seen:
                seen.add(sid)
                owned_shows.append(show)
        owned_ids.update(data_for_lib.get('tvdbIds', []))

    if not owned_ids and any(cache.get(name, {}).get('shows') for name in names):
        return jsonify(
            error='No TV shows with TheTVDB IDs found in the selected libraries.'
        ), 400

    tvdb.start_scan(
        owned_shows=owned_shows,
        owned_series_ids=owned_ids,
        show_existing=show_existing,
        library_names=names,
    )
    return jsonify(status='started', total_owned=len(owned_ids))


@tvdb_bp.route('/scan/progress', methods=['GET'])
def scan_progress():
    progress = current_app.tvdb_service.scan_progress
    if request.args.get('summary') == 'true':
        progress = {key: value for key, value in progress.items() if key != 'gaps'}
    return jsonify(progress)


@tvdb_bp.route('/scan/cancel', methods=['POST'])
def cancel_scan():
    cancelled = current_app.tvdb_service.cancel_scan()
    return jsonify(cancelled=cancelled)


@tvdb_bp.route('/ignored', methods=['GET'])
def get_ignored():
    """Return the list of ignored TheTVDB series IDs."""
    return ignored_helpers.get_ignored('ignored_shows')


@tvdb_bp.route('/ignored', methods=['POST'])
def add_ignored():
    """Add one or more shows to the ignored list."""
    return ignored_helpers.add_ignored('ignored_shows', 'tvdbId', 'tvdbIds')


@tvdb_bp.route('/ignored', methods=['DELETE'])
def remove_ignored():
    """Remove one or more shows from the ignored list."""
    return ignored_helpers.remove_ignored('ignored_shows', 'tvdbId', 'tvdbIds')
