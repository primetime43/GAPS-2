from flask import Blueprint, current_app, jsonify, request, send_file

from app.api_json import result_page, result_errors, result_error
from app.services.storage_errors import retry_read
from app.services import episode_pages, movie_store, orphans
from app.services.media_servers import media_service_for
from app.services.tv_completeness import CompletenessError, server_scope

tv_completeness_bp = Blueprint('tv_completeness', __name__)


def _connection():
    source = request.args.get('source', 'plex')
    if source not in ('plex', 'jellyfin', 'emby'):
        raise CompletenessError('Unknown media server source.')
    media = media_service_for(current_app, source)
    active = media.get_active_server()
    if not active or not active.get('server'):
        raise CompletenessError('Connect a media server first.')
    return source, media, active


@tv_completeness_bp.errorhandler(CompletenessError)
def handle_scan_error(error):
    return jsonify(error=str(error)), 400


@tv_completeness_bp.errorhandler(episode_pages.Expired)
def expired_result(error):
    return jsonify(error='Episode results changed. Refresh the results.'), 409


@result_errors
@retry_read
def _paged(scope, args):
    service = current_app.tv_completeness_service
    try:
        data = service.pages.read(service, scope, args)
    except ValueError:
        return result_error('filters')
    if hasattr(data, 'read'):
        response = send_file(data, download_name='episodes.' + args['format'], as_attachment=True)
        response.cache_control.no_store = True
        return response
    if args.get('excluded') == 'true' and data.get('window') and not args.get('exlibrary') and not args.get('exyear'):
        data['window']['cleanup'] = orphans.listing('episodes/' + scope, args.get('exsearch', ''),
                                                   specials=args.get('exspecials') == 'true')
    return result_page(data)


def _status_response(status):
    result = status.get('result')
    if not result or not isinstance(result.get('shows'), movie_store.Rows):
        return jsonify(status)
    dumps = current_app.json.dumps

    def encode(data):
        return dumps(data, separators=(',', ':')).encode()

    def chunks():
        # Each show contains nested seasons. Keep batches smaller than for films.
        yield encode({k: v for k, v in status.items() if k != 'result'})[:-1] + b',"result":'
        fields = ('shows', 'uncheckedDetails')
        yield encode({k: v for k, v in result.items() if k not in fields})[:-1]
        for field in fields:
            yield b',' + encode(field) + b':['
            for i, batch in enumerate(movie_store.batches(result[field], 16)):
                if i:
                    yield b','
                yield encode(batch)[1:-1]
            yield b']'
        yield b'}}\n'

    return current_app.response_class(chunks(), mimetype='application/json')


@tv_completeness_bp.route('', methods=['GET'])
def get_status():
    source, media, active = _connection()
    scope = server_scope(source, active, media)
    if request.args.get('summary') == 'true':
        return jsonify(current_app.tv_completeness_service.summary(scope))
    if request.args.get('paged') == 'true':
        if request.args.get('monitor') == 'true':
            progress = current_app.tv_completeness_service.manual_progress(scope)
            if progress is not None:
                return jsonify(progress)
        try:
            return _paged(scope, request.args)
        except episode_pages.Expired:
            # A scan may publish during an unpinned status poll. Only the
            # initial page can safely switch to that new generation once.
            if request.args.get('page', '1') != '1' or any(
                k in request.args for k in ('snapshotId', 'format', 'detail', 'details', 'issues')
            ):
                raise
            return _paged(scope, request.args)
    return _status_response(current_app.tv_completeness_service.status(scope))


@tv_completeness_bp.route('/scan', methods=['POST'])
def start_scan():
    source, media, active = _connection()
    data = request.get_json(silent=True)
    libraries = data.get('libraries') if isinstance(data, dict) else None
    if not isinstance(libraries, list) or not libraries or any(not isinstance(name, str) or not name for name in libraries):
        return jsonify(error='Select at least one TV library.'), 400
    current_app.tv_completeness_service.start(source, media, active, list(dict.fromkeys(libraries)))
    return jsonify(scanning=True), 202


@tv_completeness_bp.post('/scan/cancel')
def cancel_scan():
    source, media, active = _connection()
    body = request.get_json(silent=True)
    run_id = body.get('runId') if isinstance(body, dict) else None
    if not isinstance(run_id, str) or not run_id:
        return jsonify(error='An episode scan ID is required.'), 400
    accepted = current_app.tv_completeness_service.cancel(server_scope(source, active, media), run_id)
    return jsonify(cancelled=accepted), 202 if accepted else 409


@tv_completeness_bp.post('/orphans')
def remove_orphans():
    source, media, active = _connection()
    scope = server_scope(source, active, media)
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or not isinstance(body.get('search'), str) or not body.get('version'):
        return jsonify(error='Invalid selection'), 400
    service = current_app.tv_completeness_service
    with service._lock:
        if scope in service._running or not orphans.listing(
                'episodes/' + scope, body['search'], body['version'], body.get('specials') is True):
            return jsonify(error='Refresh the selection'), 409
    return '', 204


@tv_completeness_bp.route('/exclusions', methods=['PUT'])
def set_exclusion():
    source, media, active = _connection()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error='Invalid exclusion.'), 400
    tmdb_id, season, episode, exclude = (data.get(key) for key in ('tmdbId', 'season', 'episode', 'exclude'))
    if (type(tmdb_id) is not int or tmdb_id <= 0 or type(exclude) is not bool
            or (season is not None and (type(season) is not int or season < 0))
            or (episode is not None and (season is None or type(episode) is not int or episode < 0))):
        return jsonify(error='Invalid show, season, or episode exclusion.'), 400
    if request.args.get('paged') == 'true':
        scope = server_scope(source, active, media)
        args = request.args.to_dict()
        expected = args.pop('snapshotId', '')
        if not expected or any(k in args for k in ('format', 'detail', 'details', 'issues')):
            return jsonify(error='Invalid episode query.'), 400
        current_app.tv_completeness_service.set_exclusion(
            scope, tmdb_id, season, episode, exclude, expected)
        return _paged(scope, args)
    return _status_response(current_app.tv_completeness_service.set_exclusion(
        server_scope(source, active, media), tmdb_id, season, episode, exclude,
    ))
