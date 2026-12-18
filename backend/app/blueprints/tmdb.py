from flask import Blueprint, jsonify, request, current_app, redirect
from app.services.secret_fields import keep_stored_secret

tmdb_bp = Blueprint('tmdb', __name__)


@tmdb_bp.route('/tv/<int:tmdb_id>/imdb', methods=['GET'])
def tv_imdb_redirect(tmdb_id):
    imdb_id = current_app.tmdb_service.get_tv_external_ids(tmdb_id).get('imdbId')
    if imdb_id:
        return redirect(f"https://www.imdb.com/title/{imdb_id}/", code=302)
    return redirect(f"https://www.themoviedb.org/tv/{tmdb_id}", code=302)


@tmdb_bp.route('/movie/<int:tmdb_id>/imdb', methods=['GET'])
def movie_imdb_redirect(tmdb_id):
    """Resolve a TMDB movie ID to IMDb and redirect there.

    Poster/title clicks hit this when the user prefers IMDb links. The IMDb ID
    is resolved lazily (TMDB list responses don't include it) and we 302 to
    IMDb, falling back to the TMDB movie page when no IMDb ID exists.
    """
    imdb_id = current_app.tmdb_service.get_imdb_id(tmdb_id)
    if imdb_id:
        return redirect(f"https://www.imdb.com/title/{imdb_id}/", code=302)
    return redirect(f"https://www.themoviedb.org/movie/{tmdb_id}", code=302)


@tmdb_bp.route('/genres', methods=['GET'])
def get_genres():
    """Genre id→name list for the selected media type."""
    media_type = request.args.get('mediaType', 'movie')
    if media_type not in ('movie', 'tv'):
        return jsonify(error='mediaType must be movie or tv'), 400
    return jsonify(genres=current_app.tmdb_service.get_genres(media_type))


@tmdb_bp.route('/status', methods=['GET'])
def get_status():
    """Return whether a TMDB API key is configured."""
    return jsonify(hasKey=bool(current_app.tmdb_service.api_key))


@tmdb_bp.route('/test-key', methods=['POST'])
def test_key():
    stored = current_app.tmdb_service.api_key
    api_key = keep_stored_secret((request.get_json() or {}).get('api_key') or stored, stored)
    if not api_key:
        return jsonify(message='Enter a TMDB API key first.'), 400
    valid, status_code = current_app.tmdb_service.test_api_key(api_key)
    msgs = current_app.config['RESPONSE_MESSAGES']

    if valid:
        return jsonify({'message': msgs['api_key_success']})
    return jsonify({'message': msgs['api_key_failure'] + str(status_code)}), status_code


@tmdb_bp.route('/save-key', methods=['POST'])
def save_key():
    data = request.get_json() or {}
    api_key = data.get('key')
    if not api_key:
        return jsonify(message='Enter a TMDB API key first.'), 400
    valid, status_code = current_app.tmdb_service.save_api_key(api_key)
    msgs = current_app.config['RESPONSE_MESSAGES']

    if valid:
        return jsonify({'message': msgs['api_key_saved']})
    return jsonify({'message': msgs['api_key_failure'] + str(status_code)}), status_code


@tmdb_bp.route('/save-key', methods=['DELETE'])
def clear_key():
    current_app.tmdb_service.clear_api_key()
    return '', 204
