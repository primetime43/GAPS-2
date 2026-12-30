import os
import sqlite3
from flask import Flask, g, request

from app.api_json import ApiJsonProvider, result_error
from app.frontend import serve_frontend
from app.web_access import configure_web_access


def create_app(config_name=None):
    app = Flask(__name__, static_folder=None)
    app.json = ApiJsonProvider(app)

    @app.errorhandler(sqlite3.Error)
    def handle_database_error(error):
        # Also cover initial result opening, exclusions and mutations. Do
        # not repeat the request, which might have partially succeeded.
        from app.services.storage_errors import report
        return result_error(report(request.endpoint, error))

    if config_name == 'production':
        app.config.from_object('app.config.ProductionConfig')
    else:
        app.config.from_object('app.config.DevelopmentConfig')

    configure_web_access(app)

    from app.services.log_handler import configure_logging
    configure_logging(production=config_name == 'production')

    # Initialize services and store on app
    from app.services.plex_service import PlexService
    from app.services.tmdb_service import TmdbService
    from app.services.imdb_service import ImdbService
    from app.services.tvdb_service import TvdbService
    from app.services.jellyfin_service import JellyfinService
    from app.services.emby_service import EmbyService
    from app.services.schedule_service import ScheduleService
    from app.services.notification_service import NotificationService
    from app.services.radarr_service import RadarrService
    from app.services.sonarr_service import SonarrService
    from app.services.tv_completeness import TvCompletenessService
    from app.services.audio_analysis import AudioAnalysisService

    from app.services import config_store
    config_store.recover_storage()

    app.plex_service = PlexService()
    app.jellyfin_service = JellyfinService()
    app.emby_service = EmbyService()
    app.tmdb_service = TmdbService(app.config['TMDB_BASE_URL'], app.config['TMDB_IMAGE_BASE_URL'])
    app.imdb_service = ImdbService(app.config['IMDB_DATASET_URL'])
    app.tvdb_service = TvdbService(app.config['TVDB_BASE_URL'])
    app.notification_service = NotificationService()
    app.radarr_service = RadarrService()
    app.sonarr_service = SonarrService()
    app.tv_completeness_service = TvCompletenessService(app.tmdb_service)
    app.audio_analysis_service = AudioAnalysisService(app)
    app.schedule_service = ScheduleService()
    app.schedule_service.init_app(app)

    # Register blueprints under /api prefix
    from app.blueprints.plex import plex_bp
    from app.blueprints.tmdb import tmdb_bp
    from app.blueprints.imdb import imdb_bp
    from app.blueprints.libraries import libraries_bp
    from app.blueprints.recommendations import recommendations_bp
    from app.blueprints.schedule import schedule_bp
    from app.blueprints.notifications import notifications_bp
    from app.blueprints.preferences import preferences_bp
    from app.blueprints.jellyfin import jellyfin_bp
    from app.blueprints.emby import emby_bp
    from app.blueprints.logs import logs_bp
    from app.blueprints.about import about_bp
    from app.blueprints.radarr import radarr_bp
    from app.blueprints.sonarr import sonarr_bp
    from app.blueprints.tvdb import tvdb_bp
    from app.blueprints.scan_history import scan_history_bp
    from app.blueprints.actors import actors_bp
    from app.blueprints.updates import updates_bp
    from app.blueprints.tv_completeness import tv_completeness_bp
    from app.blueprints.audio_analysis import audio_analysis_bp

    app.register_blueprint(plex_bp, url_prefix='/api/plex')
    app.register_blueprint(jellyfin_bp, url_prefix='/api/jellyfin')
    app.register_blueprint(emby_bp, url_prefix='/api/emby')
    app.register_blueprint(tmdb_bp, url_prefix='/api/tmdb')
    app.register_blueprint(imdb_bp, url_prefix='/api/imdb')
    app.register_blueprint(libraries_bp, url_prefix='/api/libraries')
    app.register_blueprint(recommendations_bp, url_prefix='/api/recommendations')
    app.register_blueprint(schedule_bp, url_prefix='/api/schedule')
    app.register_blueprint(notifications_bp, url_prefix='/api/notifications')
    app.register_blueprint(preferences_bp, url_prefix='/api/preferences')
    app.register_blueprint(logs_bp, url_prefix='/api/logs')
    app.register_blueprint(about_bp, url_prefix='/api/about')
    app.register_blueprint(radarr_bp, url_prefix='/api/radarr')
    app.register_blueprint(sonarr_bp, url_prefix='/api/sonarr')
    app.register_blueprint(tvdb_bp, url_prefix='/api/tvdb')
    app.register_blueprint(scan_history_bp, url_prefix='/api/scan-history')
    app.register_blueprint(actors_bp, url_prefix='/api/actors')
    app.register_blueprint(updates_bp, url_prefix='/api/updates')
    app.register_blueprint(tv_completeness_bp, url_prefix='/api/tv-completeness')
    app.register_blueprint(audio_analysis_bp, url_prefix='/api/audio-analysis')

    from app.services.media_servers import DISCONNECTED_SCAN_SCOPE, active_scan_scope, scan_scope

    connection_changes = {'plex.save_data', 'plex.remove_active_server',
                          'jellyfin.save', 'jellyfin.remove_active_server',
                          'emby.save', 'emby.remove_active_server'}

    @app.before_request
    def remember_audio_connection():
        if request.endpoint in connection_changes:
            app.audio_analysis_service.remember_connection(request.blueprint)

    @app.before_request
    def bind_scan_scope():
        if request.blueprint in ('recommendations', 'tvdb', 'scan_history', 'schedule', 'actors'):
            payload = request.get_json(silent=True)
            source = request.args.get('source') or (payload.get('source') if isinstance(payload, dict) else None)
            g.scan_scope_token = scan_scope.set(active_scan_scope(app, source) or DISCONNECTED_SCAN_SCOPE)

    @app.teardown_request
    def reset_scan_scope(_error):
        token = g.pop('scan_scope_token', None)
        if token is not None:
            scan_scope.reset(token)

    # In production, serve Angular dist
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    dist_dir = os.path.join(backend_dir, 'frontend', 'dist', 'gaps-2')
    if not os.path.isdir(dist_dir):
        dist_dir = os.path.join(os.path.dirname(backend_dir), 'frontend', 'dist', 'gaps-2')
    if os.path.isdir(dist_dir):
        @app.route('/', defaults={'path': ''})
        @app.route('/<path:path>')
        def frontend(path):
            return serve_frontend(dist_dir, path)

    config_store.compress_archives()
    return app
