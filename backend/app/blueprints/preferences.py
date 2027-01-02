from flask import Blueprint, jsonify, request, current_app
from app.models.language import SUPPORTED_LANGUAGES, normalize_language
from app.services import config_store

preferences_bp = Blueprint('preferences', __name__)

# Mirrored on the frontend by DEFAULT_PREFERENCES in
# frontend/src/app/services/preferences.service.ts — keep the two in sync when
# adding a preference.
DEFAULTS = {
    'defaultLibrary': '',
    'moviesPerPage': 50,
    'hideOwnedByDefault': False,
    'hideFutureReleasesByDefault': False,
    'language': 'en',
    # Provider used by Find Missing TV Shows. TVDB uses official franchise
    # lists; TMDB uses its localized TV recommendations feed.
    'tvMetadataProvider': 'tvdb',
    'orphanCleanup': 'manual',
    'posterPrefetch': False,
    'imageCacheEnabled': False,
    'mediaServerTimeout': 30,
    # Rating/vote thresholds for scheduled notifications. Scan results retain
    # all titles; the Missing page stores its own reversible display filters.
    'qualityFilterEnabled': False,
    'minRating': 0.0,       # TMDB vote_average, 0–10
    'minVoteCount': 0,      # TMDB vote_count (number of ratings)
    # Where movie poster/title clicks go: 'tmdb' or 'imdb'. IMDb
    # links resolve lazily through the backend (TMDB list responses don't carry
    # IMDb IDs); TV titles use the selected TV metadata provider.
    'externalLinkProvider': 'tmdb',
    'actorTvLinkProvider': 'tvdb',
    # Show rating badges on cards, per provider. TMDB ratings are free (captured
    # at scan time); IMDb ratings require the local dataset, so they default off.
    'showImdbRatings': False,
    'showTmdbRatings': True,
    # Rating/vote sorting and result filters are independent of badge visibility.
    'ratingSource': 'tmdb',
    # Remembered Missing-view display filters (owned/missing/all view, sort,
    # genre, show-future). Pure UI state for the frontend — deliberately separate
    # from hideOwnedByDefault/hideFutureReleasesByDefault (which also drive
    # scheduled-scan counts) so browsing filters don't change scan behavior.
    # None until the user changes a filter; stored/returned as an opaque object.
    'missingFilters': None,
}


def _saved_preferences():
    saved = dict(config_store.get('preferences', {}))
    # Retired executable settings must not reappear in API responses or saves.
    saved.pop('port', None)
    saved.pop('autoOpenBrowser', None)
    saved['language'] = normalize_language(saved.get('language'))
    return saved


@preferences_bp.route('', methods=['GET'])
def get_preferences():
    saved = _saved_preferences()
    # Migrate the legacy IMDb integration toggle (config_store 'imdb'.enabled),
    # which now lives as the showImdbRatings preference.
    if 'showImdbRatings' not in saved:
        saved = {**saved, 'showImdbRatings': bool(config_store.get('imdb', {}).get('enabled', False))}
    prefs = {**DEFAULTS, **saved}
    return jsonify(prefs)


@preferences_bp.route('', methods=['POST'])
def save_preferences():
    data = request.get_json() or {}
    if 'language' in data and data['language'] not in SUPPORTED_LANGUAGES:
        return jsonify({'error': 'Unsupported language. Choose English or French.'}), 400
    if 'tvMetadataProvider' in data and data['tvMetadataProvider'] not in ('tvdb', 'tmdb'):
        return jsonify({'error': 'Unsupported TV metadata provider.'}), 400
    if data.get('orphanCleanup', 'manual') not in ('manual', 'automatic'):
        return jsonify(error='Invalid exclusion cleanup mode.'), 400
    # Only save known keys
    saved = _saved_preferences()
    for key in DEFAULTS:
        if key in data:
            saved[key] = data[key]
    config_store.put('preferences', saved)
    # Notify services of preference changes
    current_app.tmdb_service.reload_preferences()
    if hasattr(current_app, 'tvdb_service'):
        current_app.tvdb_service.reload_preferences()
    prefs = {**DEFAULTS, **saved}
    return jsonify(prefs)
