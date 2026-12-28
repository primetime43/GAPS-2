from flask import Blueprint, current_app, jsonify, request

from app.services import movie_store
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
    return _status_response(current_app.tv_completeness_service.status(server_scope(source, active, media)))


@tv_completeness_bp.route('/scan', methods=['POST'])
def start_scan():
    source, media, active = _connection()
    data = request.get_json(silent=True)
    libraries = data.get('libraries') if isinstance(data, dict) else None
    if not isinstance(libraries, list) or not libraries or any(not isinstance(name, str) or not name for name in libraries):
        return jsonify(error='Select at least one TV library.'), 400
    current_app.tv_completeness_service.start(source, media, active, list(dict.fromkeys(libraries)))
    return jsonify(scanning=True), 202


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
    return _status_response(current_app.tv_completeness_service.set_exclusion(
        server_scope(source, active, media), tmdb_id, season, episode, exclude,
    ))
