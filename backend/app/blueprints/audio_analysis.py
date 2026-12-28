from itertools import islice
from tempfile import SpooledTemporaryFile

from flask import Blueprint, current_app, jsonify, request
from werkzeug.wsgi import wrap_file

from app.services.audio_analysis import AudioAnalysisError, SOURCES, language_options
from app.services.audio_store import BATCH_SIZE
from app.services.media_servers import media_service_for, server_scope

audio_analysis_bp = Blueprint('audio_analysis', __name__)


def _connection():
    source = request.args.get('source', 'plex')
    if source not in SOURCES:
        raise AudioAnalysisError('Unknown media server source.', 'source')
    media = media_service_for(current_app, source)
    active = media.get_active_server()
    if not active or not active.get('server'):
        raise AudioAnalysisError('Connect a media server first.', 'connect')
    return source, active, server_scope(source, active, media)


@audio_analysis_bp.errorhandler(AudioAnalysisError)
def handle_error(error):
    return jsonify(error=str(error), errorKey=error.key), 400


@audio_analysis_bp.route('', methods=['GET', 'POST'])
def profiles():
    source, active, scope = _connection()
    service = current_app.audio_analysis_service
    if request.method == 'POST':
        return jsonify(service.save(source, active, request.get_json(silent=True))), 201
    saved, recoverable_count = service.list_profiles(source, active, scope)
    codes = {code for profile in saved for code in [profile['preferred'], *profile['required']] if code}
    return jsonify(profiles=saved, languages=language_options(codes),
                   recoverableCount=recoverable_count)


@audio_analysis_bp.route('/recover', methods=['POST'])
def recover_profiles():
    source, active, scope = _connection()
    recovered = current_app.audio_analysis_service.recover(source, active, scope)
    return jsonify(profiles=recovered)


@audio_analysis_bp.route('/languages', methods=['GET'])
def search_languages():
    _connection()
    query = request.args.get('query', '').strip()
    return jsonify(language_options(query=query) if 2 <= len(query) <= 80 else [])


def _snapshot_response(status, rows):
    """Keep the original JSON envelope without holding the entire decoded catalog.

    Finish reading before sending so a slow client cannot hold a SQLite reader.
    """
    def encode(value):
        return current_app.json.dumps(value, separators=(',', ':')).encode()

    result = status.pop('result')
    body = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        body.write(encode(status)[:-1])
        body.write(b',"result":')
        body.write(encode(result)[:-1])
        body.write(b',"rows":[')
        separator = b''
        while batch := list(islice(rows, BATCH_SIZE)):
            body.write(separator)
            body.write(encode(batch)[1:-1])
            separator = b','
        body.write(b']}}\n')
        length = body.tell()
        body.seek(0)
        response = current_app.response_class(wrap_file(request.environ, body), mimetype='application/json')
        response.content_length = length
        return response
    except Exception:
        body.close()
        raise


@audio_analysis_bp.route('/<profile_id>', methods=['GET', 'PUT', 'DELETE'])
def profile(profile_id):
    source, active, scope = _connection()
    service = current_app.audio_analysis_service
    if request.method == 'PUT':
        return jsonify(service.save(source, active, request.get_json(silent=True), profile_id))
    if request.method == 'DELETE':
        service.delete(scope, profile_id)
        return '', 204
    return service.status(scope, profile_id, request.args.get('summary') == 'true',
                          render_snapshot=_snapshot_response)


@audio_analysis_bp.route('/<profile_id>/scan', methods=['POST', 'DELETE'])
def scan(profile_id):
    source, active, scope = _connection()
    service = current_app.audio_analysis_service
    if request.method == 'DELETE':
        service.cancel(scope, profile_id)
    else:
        service.start(source, active, profile_id)
    return '', 202


@audio_analysis_bp.route('/<profile_id>/exclusions', methods=['PUT'])
def exclusions(profile_id):
    _, _, scope = _connection()
    return jsonify(current_app.audio_analysis_service.exclude(scope, profile_id, request.get_json(silent=True)))

