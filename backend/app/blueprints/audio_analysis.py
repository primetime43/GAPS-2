import sqlite3
from itertools import islice
from tempfile import SpooledTemporaryFile

from flask import Blueprint, current_app, jsonify, request
from werkzeug.wsgi import wrap_file

from app.api_json import result_page, result_error
from app.services import audio_pages, orphans, exclusion_store
from app.services.audio_analysis import AudioAnalysisError, SOURCES, language_options
from app.services.audio_store import BATCH_SIZE
from app.services.storage_errors import retry_read
from app.services import storage_errors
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
    kind = error.key.rsplit('.', 1)[-1]
    if kind in storage_errors.MESSAGES:
        if kind == 'filters':
            storage_errors.report('audio.query', error, 'filters')
        return result_error(kind, 'audio.error')
    return jsonify(error=str(error), errorKey=error.key), 400


@audio_analysis_bp.errorhandler(sqlite3.Error)
@audio_analysis_bp.errorhandler(OSError)
def handle_storage_error(error):
    return result_error(storage_errors.report(request.endpoint, error), 'audio.error')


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
        body.write(b',"result":' if status else b'"result":')
        body.write(encode(result)[:-1])
        body.write(b',"rows":[' if result else b'"rows":[')
        separator = b''
        while batch := list(islice(rows, BATCH_SIZE)):
            body.write(separator)
            body.write(encode(batch)[1:-1])
            separator = b','
        body.write(b']}}\n')
        length = body.tell()
        body.seek(0)

        def stream():
            with body:
                while chunk := body.read(65536):
                    yield chunk

        response = current_app.response_class(stream(), mimetype='application/json')
        # Also cover a HEAD request or disconnect before iteration starts.
        response.call_on_close(body.close)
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
                          render_snapshot=_snapshot_response, paged=request.args.get('paged') == 'true',
                          monitor=request.args.get('monitor') == 'true')


@audio_analysis_bp.post('/<profile_id>/movies', defaults={'tv': False})
@audio_analysis_bp.post('/<profile_id>/episodes', defaults={'tv': True})
@retry_read
def results_page(profile_id, tv):
    _, _, scope = _connection()
    service = current_app.audio_analysis_service
    query = request.get_json(silent=True)
    audio_pages.validate(query)
    token = query.get('snapshotId')
    profile = service.snapshot_profile(scope, profile_id, token)
    index = audio_pages.projection(scope, profile_id, profile['snapshot'])
    try:
        with storage_errors.use_projection(index):
            index.initialize(profile)
            if index.tv != tv:
                raise AudioAnalysisError('Invalid media type.', 'filters')
            service.snapshot_profile(scope, profile_id, token)
            index.select(query, profile)
            if query.get('format'):
                file = audio_pages.export_file(index, query)
                try:
                    # Rehydration reads the immutable run in short transactions.
                    # Never deliver a partial file if publication retired that run.
                    service.snapshot_profile(scope, profile_id, token)
                except BaseException:
                    file.close()
                    raise
                mime = ('text/csv' if query['format'] == 'csv' else
                        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                response = current_app.response_class(wrap_file(request.environ, file), mimetype=mime)
                response.cache_control.no_store = True
                response.headers['Content-Disposition'] = 'attachment'
                return response
            result = index.page(query)
            service.snapshot_profile(scope, profile_id, token)
            if query['excluded'] and 'groups' in result:
                f = query['filters']
                if (f['view'] in ('matching', 'all') and not f.get('languageCount')
                        and f['grouped'] != 'standalone' and not any(f.get(k) for k in (
                            'library', 'available', 'missing', 'missingPreferred', 'monolingual',
                            'multilingualWithoutPreferred', 'unknown', 'inconsistent'))):
                    result['cleanup'] = orphans.listing(exclusion_store.audio_key(profile), f['query'])
        return result_page(result)
    except (sqlite3.Error, OSError, ValueError) as exc:
        service.snapshot_profile(scope, profile_id, token)
        operation = 'audio.export' if query.get('format') else ('audio.episodes' if tv else 'audio.movies')
        raise AudioAnalysisError.failure(exc, operation) from exc


@audio_analysis_bp.route('/<profile_id>/scan', methods=['POST', 'DELETE'])
def scan(profile_id):
    source, active, scope = _connection()
    service = current_app.audio_analysis_service
    if request.method == 'DELETE':
        service.cancel(scope, profile_id)
    else:
        service.start(source, active, profile_id)
    return '', 202


@audio_analysis_bp.post('/<profile_id>/orphans')
def remove_orphans(profile_id):
    _, _, scope = _connection()
    service = current_app.audio_analysis_service
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or not isinstance(body.get('search'), str) or not body.get('version'):
        return jsonify(error='Invalid selection'), 400
    with service._lock:
        profile = service.snapshot_profile(scope, profile_id, body.get('snapshotId'))
        if profile_id in service._running or not orphans.listing(
                exclusion_store.audio_key(profile), body['search'], body['version']):
            return jsonify(error='Refresh the selection'), 409
    return '', 204


@audio_analysis_bp.route('/<profile_id>/exclusions', methods=['PUT'])
def exclusions(profile_id):
    _, _, scope = _connection()
    return jsonify(current_app.audio_analysis_service.exclude(scope, profile_id, request.get_json(silent=True)))

