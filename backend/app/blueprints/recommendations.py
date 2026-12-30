from app.blueprints.scan_response import scan_response

from app.services import movie_pages, movie_store
from flask import Blueprint, jsonify, request, current_app, send_file
from app.services.media_servers import media_service_for, load_library_cache, load_scan_library_cache
from app.blueprints import ignored_helpers
from app.api_json import result_page, result_errors, result_error
from app.services.storage_errors import retry_read

recommendations_bp = Blueprint('recommendations', __name__)


def _get_service(source: str):
    """Get the appropriate media server service."""
    return media_service_for(current_app, source)


@recommendations_bp.route('/movie', methods=['GET'])
def get_gaps_for_movie():
    """Find collection gaps for a single movie."""
    movie_id = request.args.get('movieId', type=int)
    imdb_id = request.args.get('imdbId', default=None, type=str)
    title = request.args.get('title', default=None, type=str)
    year = request.args.get('year', default=None, type=int)
    library_name = request.args.get('libraryName', default='', type=str)
    library_names = request.args.getlist('libraryNames')
    source = request.args.get('source', default='plex', type=str)
    show_existing = request.args.get('showExisting', 'false').lower() == 'true'

    if not movie_id and not imdb_id and not title:
        return jsonify(error='movieId, imdbId, or title parameter is required'), 400

    api_key = current_app.tmdb_service.api_key
    if not api_key:
        return jsonify(error='No TMDB API key configured'), 400

    # Merge owned IDs from all specified libraries
    names = library_names if library_names else ([library_name] if library_name else [])
    cache, error = load_library_cache(_get_service(source), names, 'movie')
    if error:
        return jsonify(error=error), 502
    owned_ids = movie_store.IdSet()
    for name in names:
        library_data = cache.get(name, {})
        owned_ids.update(library_data.get('tmdbIds', []))

    gaps, error = current_app.tmdb_service.find_gaps_for_movie(
        api_key=api_key,
        tmdb_id=movie_id,
        owned_tmdb_ids=owned_ids,
        show_existing=show_existing,
        imdb_id=imdb_id,
        title=title,
        year=year,
    )

    if error:
        return jsonify(error=error), 500

    if request.args.get('paged') == 'true':
        return jsonify(movie_pages.open_results(dict(gaps=gaps), single=True))
    return jsonify(gaps=gaps)


@recommendations_bp.route('/results', methods=['POST'])
@result_errors
def movie_results():
    data = request.get_json(silent=True)
    try:
        # This endpoint also applies bulk exclusion changes. Never replay a write.
        query = movie_pages.query if isinstance(data, dict) and data.get('action') else _read_results
        result = query(current_app, data)
    except ValueError:
        return result_error('filters')
    except movie_pages.Expired:
        return jsonify(error='Movie results changed. Reopen the results.'), 409
    if data.get('format'):
        response = send_file(result, download_name='gaps.' + data['format'], as_attachment=True)
        response.cache_control.no_store = True
        return response
    return result_page(result)


@retry_read
def _read_results(app, data):
    return movie_pages.query(app, data)


@recommendations_bp.route('/similar', methods=['GET'])
def get_similar_movies():
    """Find TMDB movies similar to one owned movie and mark library ownership."""
    movie_id = request.args.get('movieId', type=int)
    library_names = request.args.getlist('libraryNames')
    source = request.args.get('source', default='plex', type=str)

    if not movie_id:
        return jsonify(error='movieId (TMDB ID) parameter is required'), 400
    if not library_names:
        return jsonify(error='At least one libraryNames parameter is required'), 400

    api_key = current_app.tmdb_service.api_key
    if not api_key:
        return jsonify(error='No TMDB API key configured'), 400

    cache, error = load_library_cache(_get_service(source), library_names, 'movie')
    if error:
        return jsonify(error=error), 502
    ownership = movie_store.Ownership(cache, library_names)
    movies, error = current_app.tmdb_service.find_similar_movies(
        api_key=api_key,
        tmdb_id=movie_id,
        owned_tmdb_ids=ownership,
        owned_title_year=ownership,
    )
    if error:
        return jsonify(error=error), 502
    return jsonify(gaps=movies)


@recommendations_bp.route('/similar/tv', methods=['GET'])
def get_similar_shows():
    """Recommend series and match ownership across TV provider IDs."""
    tmdb = current_app.tmdb_service
    tmdb_id = request.args.get('tmdbId', type=int)
    tvdb_id = request.args.get('tvdbId', type=int)
    imdb_id = request.args.get('imdbId', '').strip()
    names = request.args.getlist('libraryNames')
    if not any((tmdb_id, tvdb_id, imdb_id)):
        return jsonify(error='A TMDB, TVDB, or IMDb series ID is required'), 400
    if not names:
        return jsonify(error='At least one libraryNames parameter is required'), 400
    if not tmdb.api_key:
        return jsonify(error='No TMDB API key configured'), 400

    cache, error = load_library_cache(_get_service(request.args.get('source', 'plex')), names, 'tv')
    if error:
        return jsonify(error=error), 502
    if not tmdb_id:
        tmdb_id, error = tmdb.resolve_tv_tmdb_id(tvdb_id, imdb_id)
        if error:
            return jsonify(error=error), 502

    owned = {key: set() for key in ('tmdbId', 'tvdbId', 'imdbId')}
    title_year = set()
    for name in names:
        for show in cache.get(name, {}).get('shows', []):
            for key, values in owned.items():
                if show.get(key):
                    values.add(str(show[key]))
            title, year = (show.get('name') or '').strip().lower(), str(show.get('year') or '')
            if title and year.isdigit():
                title_year.add(f'{title}|{year}')
    rows, error = tmdb.find_similar_shows(
        api_key=tmdb.api_key, tmdb_id=tmdb_id,
        owned_tmdb_ids={int(value) for value in owned['tmdbId'] if value.isdigit()},
        owned_title_year=title_year,
    )
    if error:
        return jsonify(error=error), 502
    mappings = tmdb.get_tv_external_ids_batch([row['tmdbId'] for row in rows])
    for row, mapping in zip(rows, mappings):
        row.update(mapping)
        row['owned'] = row['owned'] or any(
            row.get(key) and str(row[key]) in values for key, values in owned.items()
        )
    return jsonify(gaps=rows)


@recommendations_bp.route('/scan', methods=['POST'])
def scan_library_gaps():
    """Start a library scan in the background."""
    data = request.get_json() or {}
    library_name = data.get('libraryName', '')
    library_names = data.get('libraryNames', [])
    source = data.get('source', 'plex')
    show_existing = data.get('showExisting', False)
    fresh_scan = data.get('freshScan', False)
    # Request an incremental update when the previous scan can be reused.
    incremental = data.get('incremental', False) and not fresh_scan

    # Support both single and multiple library names
    names = library_names if library_names else ([library_name] if library_name else [])
    if not names:
        return jsonify(error='libraryName or libraryNames is required'), 400

    api_key = current_app.tmdb_service.api_key
    if not api_key:
        return jsonify(error='No TMDB API key configured'), 400

    tmdb = current_app.tmdb_service

    if tmdb.scan_progress.get('status') == 'scanning':
        return jsonify(error='A scan is already in progress'), 409

    if fresh_scan:
        tmdb.clear_cache()
    cache, error = load_scan_library_cache(current_app, source, names, 'movie')
    if error:
        return jsonify(error=error), 502

    owned_movies, owned_ids = movie_store.merge(cache, names)
    used_incremental = tmdb.start_scan(
        api_key=api_key,
        owned_movies=owned_movies,
        owned_tmdb_ids=owned_ids,
        show_existing=show_existing,
        library_names=names,
        incremental=incremental,
    )

    return jsonify(
        status='started',
        total=len(owned_movies),
        # 'full' when an incremental scan was requested but no compatible prior
        # scan existed, so the client can tell the user it ran a full scan.
        mode='incremental' if used_incremental else 'full',
    )


@recommendations_bp.route('/scan/progress', methods=['GET'])
def scan_progress():
    """Poll for scan progress."""
    service = current_app.tmdb_service
    progress = service.last_completed_scan if request.args.get('completed') == 'true' else service.scan_progress
    if request.args.get('summary') == 'true':
        progress = {key: value for key, value in progress.items() if key != 'gaps'}
    elif request.args.get('paged') == 'true' and progress.get('status') == 'done':
        return jsonify(movie_pages.open_results(progress))
    return scan_response(progress)


@recommendations_bp.route('/scan/cancel', methods=['POST'])
def cancel_scan():
    """Request the running scan stop."""
    cancelled = current_app.tmdb_service.cancel_scan()
    return jsonify(cancelled=cancelled)


@recommendations_bp.route('/ignored', methods=['GET'])
def get_ignored():
    """Return the list of ignored TMDB IDs."""
    return ignored_helpers.get_ignored('ignored_movies')


@recommendations_bp.route('/ignored', methods=['POST'])
def add_ignored():
    """Add one or more movies to the ignored list."""
    return ignored_helpers.add_ignored('ignored_movies', 'tmdbId', 'tmdbIds')


@recommendations_bp.route('/ignored', methods=['DELETE'])
def remove_ignored():
    """Remove one or more movies from the ignored list."""
    return ignored_helpers.remove_ignored('ignored_movies', 'tmdbId', 'tmdbIds')
