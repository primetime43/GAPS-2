import hashlib
import json
import re

from flask import Blueprint, current_app, jsonify, request

from app.blueprints.scan_response import scan_response
from app.services import history_export, movie_pages, movie_store, scan_history
from app.services.storage_errors import retry_read
from app.api_json import result_errors
from app.services.media_servers import scan_scope

scan_history_bp = Blueprint('scan_history', __name__)


@scan_history_bp.route('', methods=['GET'])
@result_errors
@retry_read
def get_scan_history():
    """Return recent scan history with the latest entry per media type.

    Query params:
      - mediaType: 'movie' | 'tv' (optional filter)
      - limit: int (optional cap on the returned list)

    Gap lists are omitted to keep the payload small; fetch a single entry
    via `/api/scan-history/<id>` to get its gaps for export.
    """
    media_type = request.args.get('mediaType', default=None, type=str)
    if media_type not in ('movie', 'tv'):
        media_type = None
    limit = request.args.get('limit', default=None, type=int)
    paged = any(k in request.args for k in ('page', 'pageSize', 'snapshotId'))
    if paged:
        page = request.args.get('page', '1')
        size = request.args.get('pageSize', '10')
        snapshot = request.args.get('snapshotId')
        if ('limit' in request.args or request.args.get('mediaType') not in (None, 'movie', 'tv')
                or any(len(request.args.getlist(k)) != 1 for k in request.args)
                or not re.fullmatch('[1-9][0-9]{0,8}', page)
                or not re.fullmatch('[1-9][0-9]?', size) or int(size) > 50
                or (snapshot is not None and not re.fullmatch('[a-f0-9]{64}', snapshot))):
            return jsonify(error='Invalid history page'), 400
        page, size = int(page), int(size)
    entries = scan_history.load()
    history = [e for e in entries if not media_type or e.get('mediaType') == media_type]
    if paged:
        # Summaries are already capped at 50. Never iterate the gaps for a page.
        version = hashlib.sha256(json.dumps([scan_scope.get(), history], sort_keys=True).encode()).hexdigest()
        if snapshot and snapshot != version:
            page = 1
        total = len(history)
        page = min(page, max(1, (total + size - 1) // size))
        return jsonify(history=history[(page - 1) * size:page * size], total=total,
                       page=page, pageSize=size, snapshotId=version)
    return jsonify(
        history=history[:limit] if limit and limit > 0 else history,
        lastMovie=next((e for e in entries if e.get('mediaType') == 'movie'), None),
        lastTv=next((e for e in entries if e.get('mediaType') == 'tv'), None),
    )


@scan_history_bp.route('/<entry_id>', methods=['GET'])
@result_errors
@retry_read
def get_scan_entry(entry_id: str):
    """Return a single history entry (including its gaps) by id."""
    entry = scan_history.get_by_id(entry_id)
    if not entry:
        return jsonify(error='Scan history entry not found'), 404
    if 'format' in request.args:
        fmt = request.args['format']
        language = request.args.get('language', 'en')
        if (fmt not in ('csv', 'xlsx') or language not in ('fr', 'en')
                or any(len(request.args.getlist(k)) != 1 for k in request.args)):
            return jsonify(error='Invalid export parameters'), 400
        if entry.get('status') != 'success' or not entry.get('gaps'):
            return jsonify(error='No gap details stored for this scan.'), 409
        if fmt == 'csv':
            chunks = history_export.csv_chunks(entry, language)
            mime = 'text/csv'
        else:
            chunks = history_export.xlsx_chunks(entry, language)
            mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        prefix = 'tv' if entry.get('mediaType') == 'tv' else 'movie'
        date = re.sub(r'[^0-9T-]', '-', (entry.get('timestamp') or '')[:19]) or 'export'
        response = current_app.response_class(chunks, mimetype=mime)
        response.headers.set('Content-Disposition', 'attachment', filename=f'{prefix}-scan-{date}.{fmt}')
        response.cache_control.no_store = True
        return response
    return scan_response(entry)


@scan_history_bp.route('/<entry_id>/gaps', methods=['GET'])
@result_errors
def get_scan_entry_gaps(entry_id: str):
    """Return a saved scan's gap list rehydrated for the Missing view.

    Display fields are re-attached from the warm TMDB/TheTVDB caches, with
    stored poster URLs surviving cache expiry. Legacy entries missing posters
    recover them from the provider and save them for subsequent visits.
    """
    entry = scan_history.get_by_id(entry_id)
    if not entry:
        return jsonify(error='Scan history entry not found'), 404
    media_type = 'tv' if entry.get('mediaType') == 'tv' else 'movie'
    provider = entry.get('provider') or ('tvdb' if media_type == 'tv' else 'tmdb')
    stored = entry.get('gaps') or []
    if media_type == 'tv' and provider == 'tmdb':
        service = current_app.tmdb_service
        hydrate = service.hydrate_tv_gaps
        poster_loader = service.get_tv_history_posters
    else:
        service = current_app.tvdb_service if media_type == 'tv' else current_app.tmdb_service
        hydrate = service.hydrate_gaps
        poster_loader = service.get_history_posters
    # Only cache reads can be deferred past Flask request teardown. Keep
    # provider lookups and scoped history updates inside the request.
    stream = isinstance(stored, movie_store.Rows) and stored.has_stored_posters()
    gaps = stored if stream else scan_history.reopen(entry_id, media_type, provider, stored, hydrate, poster_loader)
    result = dict(
        gaps=gaps,
        mediaType=media_type,
        provider=provider,
        libraries=entry.get('libraries') or [],
        totalOwned=entry.get('totalOwned') or 0,
        timestamp=entry.get('timestamp'),
        rating_filter_complete=bool(entry.get('rating_filter_complete')),
        scan_warning=entry.get('message', '') if entry.get('status') == 'partial' else '',
    )
    if request.args.get('paged') == 'true':
        return jsonify(movie_pages.open_results(
            result, entry_id, hydrate if stream else None, series=provider if media_type == 'tv' else None))
    return scan_response(result, transform=hydrate if stream else None)
