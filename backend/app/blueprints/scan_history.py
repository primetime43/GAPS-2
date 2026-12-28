from flask import Blueprint, current_app, jsonify, request
from app.blueprints.scan_response import scan_response
from app.services import movie_store, scan_history

scan_history_bp = Blueprint('scan_history', __name__)


@scan_history_bp.route('', methods=['GET'])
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
    entries = scan_history.load()
    history = [e for e in entries if not media_type or e.get('mediaType') == media_type]
    return jsonify(
        history=history[:limit] if limit and limit > 0 else history,
        lastMovie=next((e for e in entries if e.get('mediaType') == 'movie'), None),
        lastTv=next((e for e in entries if e.get('mediaType') == 'tv'), None),
    )


@scan_history_bp.route('/<entry_id>', methods=['GET'])
def get_scan_entry(entry_id: str):
    """Return a single history entry (including its gaps) by id."""
    entry = scan_history.get_by_id(entry_id)
    if not entry:
        return jsonify(error='Scan history entry not found'), 404
    return scan_response(entry)


@scan_history_bp.route('/<entry_id>/gaps', methods=['GET'])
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
    return scan_response(dict(
        gaps=gaps,
        mediaType=media_type,
        provider=provider,
        libraries=entry.get('libraries') or [],
        totalOwned=entry.get('totalOwned') or 0,
        timestamp=entry.get('timestamp'),
        rating_filter_complete=bool(entry.get('rating_filter_complete')),
        scan_warning=entry.get('message', '') if entry.get('status') == 'partial' else '',
    ), transform=hydrate if stream else None)
