import logging
import re
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from tzlocal import get_localzone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from app.services import config_store, movie_store, scan_history
from app.services.media_servers import (
    DISCONNECTED_SCAN_SCOPE, active_scan_scope, collect_tv_inventory,
    load_scan_library_cache, media_service_for, scan_scope,
)
from app.services.redaction import redact_sensitive_text, redact_text_field
from app.services.tv_completeness import CompletenessError
from app.services.tvdb_service import TvdbScanError

logger = logging.getLogger(__name__)

HISTORY_KEY = 'schedule_run_history'
LEGACY_LAST_RUN_KEY = 'schedule_last_run'  # 2.4.0 single-record format; migrated on first new write
DEFAULT_HISTORY_LIMIT = 50
HISTORY_LIMIT_KEY = 'schedule_history_limit'
MIN_HISTORY_LIMIT = 10
MAX_HISTORY_LIMIT = 500
_HISTORY_LOCK = threading.RLock()

# Schedule frequencies. The time of day (hour/minute) and, for weekly, the day
# of week are user-configurable — only the cadence is fixed per option.
SCHEDULE_FREQUENCIES = {
    'hourly': 'Hourly',
    'daily': 'Daily',
    'weekly': 'Weekly',
    'biweekly': 'Bi-weekly (1st & 15th)',
    'monthly': 'Monthly (1st)',
}

DAY_NAMES = {
    'mon': 'Monday', 'tue': 'Tuesday', 'wed': 'Wednesday', 'thu': 'Thursday',
    'fri': 'Friday', 'sat': 'Saturday', 'sun': 'Sunday',
}

DEFAULT_HOUR = 4
DEFAULT_MINUTE = 0
DEFAULT_DOW = 'mon'

MOVIE_JOB_ID = 'scheduled_movie_scan'
TV_JOB_ID = 'scheduled_tv_scan'
EPISODE_JOB_ID = 'scheduled_episode_scan'


def _build_trigger(preset: str, hour: int, minute: int, day_of_week: str, time_zone: str | None = None):
    """Build a CronTrigger for a frequency at the chosen time. Hourly ignores
    the hour (runs every hour at the top); only weekly uses day_of_week."""
    zone = ZoneInfo(time_zone) if time_zone else get_localzone()
    if preset == 'hourly':
        return CronTrigger(minute=0, timezone=zone)
    if preset == 'daily':
        return CronTrigger(hour=hour, minute=minute, timezone=zone)
    if preset == 'weekly':
        return CronTrigger(day_of_week=day_of_week, hour=hour, minute=minute, timezone=zone)
    if preset == 'biweekly':
        return CronTrigger(day='1,15', hour=hour, minute=minute, timezone=zone)
    if preset == 'monthly':
        return CronTrigger(day=1, hour=hour, minute=minute, timezone=zone)
    return None


def _format_time(hour: int, minute: int) -> str:
    suffix = 'AM' if hour < 12 else 'PM'
    h12 = hour % 12 or 12
    return f"{h12}:{minute:02d} {suffix}"


def _describe(preset: str, hour: int, minute: int, day_of_week: str) -> str:
    """Human-readable description of a schedule, e.g. 'Weekly on Wednesday at 6:00 AM'."""
    if preset == 'hourly':
        return 'Hourly (on the hour)'
    when = _format_time(hour, minute)
    if preset == 'daily':
        return f"Daily at {when}"
    if preset == 'weekly':
        return f"Weekly on {DAY_NAMES.get(day_of_week, 'Monday')} at {when}"
    if preset == 'biweekly':
        return f"Bi-weekly (1st & 15th) at {when}"
    if preset == 'monthly':
        return f"Monthly (1st) at {when}"
    return SCHEDULE_FREQUENCIES.get(preset, '')


class ScheduleService:
    """Independent movie, TV franchise, and episode completeness schedules."""

    def __init__(self):
        self._scheduler = BackgroundScheduler(daemon=True)
        self._scheduler.start()
        self._app = None  # Set after app init

    def shutdown(self):
        if self._scheduler.running:
            self._scheduler.shutdown(wait=True)

    def init_app(self, app):
        """Store app reference and restore saved schedules."""
        self._app = app
        cfg = self._load_config()
        for key, (job_id, callback) in self._scan_jobs().items():
            block = cfg.get(key, {})
            if block.get('enabled') and block.get('preset') in SCHEDULE_FREQUENCIES:
                self._add_job(job_id, block, callback)
        if hasattr(app, 'audio_analysis_service'):
            for profile in app.audio_analysis_service.scheduled_profiles():
                self.set_audio_schedule(profile)

    def set_audio_schedule(self, profile):
        job_id = f"audio_scan_{profile['id']}"
        schedule = profile['schedule']
        if schedule is None:
            if self._scheduler.get_job(job_id):
                self._scheduler.remove_job(job_id)
            return
        trigger = _build_trigger(schedule['preset'], schedule['hour'], schedule['minute'],
                                 schedule['day'], schedule['zone'])
        self._scheduler.add_job(self._app.audio_analysis_service.run_scheduled, trigger, id=job_id,
                                args=[profile['id']], replace_existing=True, coalesce=True, max_instances=1)

    def next_audio_run(self, profile_id):
        job = self._scheduler.get_job(f'audio_scan_{profile_id}')
        return job.next_run_time.astimezone(timezone.utc).isoformat() if job and job.next_run_time else None

    def _scan_jobs(self):
        return {
            'movie': (MOVIE_JOB_ID, self._run_movie_scan_job),
            'tv': (TV_JOB_ID, self._run_tv_scan_job),
            'episodes': (EPISODE_JOB_ID, self._run_episode_scan_job),
        }

    # -- Config (nested movie/tv shape, migrated from the old flat format) --

    def _load_config(self) -> dict:
        saved = config_store.get('schedule', {}) or {}
        if any(key in saved for key in ('movie', 'tv', 'episodes')):
            return saved
        if not saved:
            return {'source': 'plex', 'movie': {}, 'tv': {}}
        # Migrate the legacy flat {enabled, preset, library, tv_library, source} shape.
        migrated = {'source': saved.get('source', 'plex'), 'movie': {}, 'tv': {}}
        enabled = saved.get('enabled', False)
        preset = saved.get('preset', '')
        if saved.get('library'):
            migrated['movie'] = {'enabled': enabled, 'preset': preset, 'library': saved['library']}
        if saved.get('tv_library'):
            migrated['tv'] = {'enabled': enabled, 'preset': preset, 'library': saved['tv_library']}
        config_store.put('schedule', migrated)
        return migrated

    def _get_media_service(self, source: str):
        return media_service_for(self._app, source)

    @staticmethod
    def _block_libraries(block: dict) -> list[str]:
        """The libraries a schedule block targets, with back-compat for the old
        single-`library` field (pre multi-library)."""
        libs = block.get('libraries')
        if isinstance(libs, list) and libs:
            return [str(x) for x in libs if x]
        single = block.get('library')
        return [single] if single else []

    # -- Job wrappers --

    def _run_movie_scan_job(self):
        if not self._app:
            logger.error("Scheduled movie scan skipped: app context not initialized")
            return
        with self._app.app_context():
            cfg = self._load_config()
            libraries = self._block_libraries(cfg.get('movie', {}))
            source = cfg.get('movie', {}).get('source', cfg.get('source', 'plex'))
            if libraries:
                self._run_for_connection(self._run_movie_scan, libraries, source)

    def _run_tv_scan_job(self):
        if not self._app:
            logger.error("Scheduled TV scan skipped: app context not initialized")
            return
        with self._app.app_context():
            cfg = self._load_config()
            libraries = self._block_libraries(cfg.get('tv', {}))
            source = cfg.get('tv', {}).get('source', cfg.get('source', 'plex'))
            if libraries:
                self._run_for_connection(self._run_tv_scan, libraries, source)

    def _run_episode_scan_job(self):
        with self._app.app_context():
            cfg = self._load_config()
            block = cfg.get('episodes', {})
            libraries = self._block_libraries(block)
            if not libraries:
                return
            source = block.get('source', cfg.get('source', 'plex'))
            self._run_for_connection(self._run_episode_scan, libraries, source)

    def _run_for_connection(self, scan, libraries, source):
        token = scan_scope.set(active_scan_scope(self._app, source) or DISCONNECTED_SCAN_SCOPE)
        try:
            scan(libraries, source)
        finally:
            scan_scope.reset(token)

    def _run_episode_scan(self, libraries, source):
        media = self._get_media_service(source)
        active = media.get_active_server() or {}
        server = active.get('server', '')
        context = dict(libraries=libraries, source=source, server=server, media_type='episodes')
        try:
            if not server:
                raise CompletenessError('No active media server.')
            result, error = self._app.tv_completeness_service.run_scheduled(source, media, active, libraries)
        except CompletenessError as error:
            self._record_last_run(status='skipped', message=str(error), **context)
            return
        if error:
            self._record_last_run(status='error', message=error, **context)
            return
        count = result['incompleteCount']
        unchecked = result['uncheckedCount']
        label = 'show' if unchecked == 1 else 'shows'
        self._record_last_run(status='partial' if unchecked else 'success', missing=count,
                              total_owned=result['checkedCount'], unchecked_count=unchecked,
                              message=f'{unchecked} {label} could not be checked.' if unchecked else '', **context)
        self._app.notification_service.email_tv_completeness(count, unchecked, ', '.join(libraries))

    def _run_movie_scan(self, library_names: list[str], source: str):
        label = ', '.join(library_names)
        server = ''
        try:
            logger.info("Scheduled movie scan started for libraries %s (source=%s)", library_names, source)
            tmdb = self._app.tmdb_service
            media_service = self._get_media_service(source)
            active = media_service.get_active_server()
            server = active.get('server', '') if isinstance(active, dict) else ''

            api_key = tmdb.api_key
            if not api_key:
                logger.warning("Scheduled movie scan skipped: no TMDB API key configured")
                self._record_last_run(
                    status='skipped', libraries=library_names, source=source, server=server, message='no TMDB API key configured'
                )
                return

            # Re-fetch every run so the scan sees titles added since the in-memory
            # cache was loaded (it otherwise persists for the process lifetime).
            # Merge owned movies across all selected libraries, deduped the same
            # way the Missing-page scan does.
            cache, error = load_scan_library_cache(self._app, source, library_names, 'movie')
            if error:
                self._record_last_run(status='error', libraries=library_names, source=source, server=server, message=error)
                return

            owned_movies, owned_ids = movie_store.merge(cache, library_names)
            del cache  # The merged inventory owns the references it still needs.
            result = tmdb.find_collection_gaps(
                api_key=api_key, owned_movies=owned_movies, owned_tmdb_ids=owned_ids, show_existing=True,
            )
            if result.error:
                logger.error("Scheduled movie scan failed for %s: %s", library_names, result.error)
                self._record_last_run(status='error', libraries=library_names, source=source, server=server, message=result.error)
                return

            completed_at = datetime.now(timezone.utc).isoformat()
            missing = scan_history.actionable_missing('movie', result.gaps)
            self._archive_result('movie', library_names, owned_ids, missing, result.warning, completed_at)
            tmdb.persist_last_scan(
                result.gaps, owned_movies, owned_ids, library_names, completed_at, warning=result.warning,
            )
            collections = len(movie_store.IdSet(g['collectionName'] for g in missing)) if missing else 0
            logger.info(
                "Scheduled movie scan complete for %s: %d missing across %d collections",
                library_names, len(missing), collections,
            )
            self._record_last_run(
                status='partial' if result.warning else 'success',
                libraries=library_names, source=source, server=server, missing=len(missing),
                collections=collections, total_owned=len(owned_ids),
                gaps=missing, message=result.warning, archived_at=completed_at,
            )
            if not owned_movies:
                return
            notification_gaps = tmdb.notification_gaps(missing)
            notification_collections = (collections if notification_gaps is missing else
                                        len(movie_store.IdSet(g['collectionName'] for g in notification_gaps)))
            verification = {}
            if result.warning:
                verification = {
                    'checked_items': result.checked_count,
                    'unchecked_items': result.unchecked_count,
                }
            self._app.notification_service.notify_scan_results(
                len(notification_gaps), notification_collections, label, media_type='movie', **verification,
            )
        except Exception as e:
            logger.exception("Scheduled movie scan crashed unexpectedly")
            self._record_last_run(status='error', libraries=library_names, source=source, server=server, message=str(e))

    def _run_tv_scan(self, library_names: list[str], source: str):
        label = ', '.join(library_names)
        server = ''
        try:
            logger.info("Scheduled TV scan started for libraries %s (source=%s)", library_names, source)
            provider = (config_store.get('preferences', {}) or {}).get('tvMetadataProvider', 'tvdb')
            provider = provider if provider in ('tvdb', 'tmdb') else 'tvdb'
            tvdb = self._app.tvdb_service
            tmdb = self._app.tmdb_service
            media_service = self._get_media_service(source)
            active = media_service.get_active_server()
            server = active.get('server', '') if isinstance(active, dict) else ''

            if provider == 'tvdb' and not tvdb.is_configured:
                logger.warning("Scheduled TV scan skipped: TheTVDB not configured")
                self._record_last_run(
                    status='skipped', libraries=library_names, source=source, server=server,
                    message='TheTVDB not configured', media_type='tv', provider=provider,
                )
                return
            if provider == 'tmdb' and not tmdb.api_key:
                logger.warning("Scheduled TV scan skipped: TMDB not configured")
                self._record_last_run(
                    status='skipped', libraries=library_names, source=source, server=server,
                    message='TMDB not configured', media_type='tv', provider=provider,
                )
                return

            # Re-fetch every run so the scan sees shows added since the cache was
            # loaded; merge owned shows across all selected libraries.
            cache, error = load_scan_library_cache(self._app, source, library_names, 'tv')
            if error:
                self._record_last_run(status='error', libraries=library_names, source=source, server=server, message=error, media_type='tv', provider=provider)
                return

            owned_shows, owned_ids = collect_tv_inventory(
                cache, library_names, provider, include_unidentified=True,
            )

            if owned_shows and not owned_ids:
                logger.warning("Scheduled TV scan skipped: libraries %s have no shows with %s IDs", library_names, provider.upper())
                self._record_last_run(
                    status='skipped', libraries=library_names, source=source, server=server,
                    message=f'libraries have no shows with {"TMDB" if provider == "tmdb" else "TheTVDB"} IDs',
                    media_type='tv', provider=provider,
                )
                return

            if provider == 'tmdb':
                result = tmdb.find_tv_recommendation_gaps(owned_shows, owned_ids, show_existing=True)
                if result.error:
                    logger.warning("Scheduled TMDB TV scan failed for %s: %s", library_names, result.error)
                    self._record_last_run(
                        status='error', libraries=library_names, source=source, server=server,
                        message=result.error, media_type='tv', provider=provider,
                    )
                    return
            else:
                result = tvdb.find_franchise_gaps(owned_shows, owned_ids, show_existing=True)

            completed_at = datetime.now(timezone.utc).isoformat()
            warning = result.warning
            missing = scan_history.actionable_missing('tv', result.gaps, provider)
            self._archive_result('tv', library_names, owned_ids, missing, warning, completed_at, provider)
            persist = tmdb.persist_last_tv_scan if provider == 'tmdb' else tvdb.persist_last_scan
            persist(result, owned_ids, library_names, completed_at)
            group_key = 'recommendationSource' if provider == 'tmdb' else 'franchiseName'
            franchises = len(movie_store.IdSet(g.get(group_key) or '' for g in missing)) if missing else 0
            logger.info(
                "Scheduled TV scan complete for %s: %d missing across %d franchises",
                library_names, len(missing), franchises,
            )
            self._record_last_run(
                status='partial' if warning else 'success',
                libraries=library_names, source=source, server=server, missing=len(missing),
                collections=franchises, media_type='tv', total_owned=len(owned_ids),
                gaps=missing, provider=provider, message=warning, archived_at=completed_at,
            )
            if not owned_shows:
                return
            verification = {}
            if warning:
                verification = {'checked_items': result.checked_count, 'unchecked_items': result.unchecked_count}
                if provider == 'tvdb':
                    verification['provider'] = provider
            self._app.notification_service.notify_scan_results(
                len(missing), franchises, label, media_type='tv', **verification,
            )
        except Exception as e:
            if isinstance(e, TvdbScanError):
                logger.warning("Scheduled TV scan failed for %s: %s", library_names, e)
            else:
                logger.exception("Scheduled TV scan crashed unexpectedly")
            self._record_last_run(status='error', libraries=library_names, source=source, server=server, message=str(e), media_type='tv', provider=locals().get('provider'))

    # -- Run history --

    @staticmethod
    def _archive_result(media_type, libraries, owned_ids, gaps, warning, completed_at, provider=None):
        # A dashboard can open a persisted result immediately, even after restart.
        scan_history.record(
            media_type=media_type, libraries=list(libraries), total_owned=len(owned_ids),
            missing=len(gaps), trigger='scheduled', provider=provider, gaps=gaps,
            status='partial' if warning else 'success', message=warning, completed_at=completed_at,
        )

    @staticmethod
    def _record_last_run(
        status: str,
        libraries: list[str],
        missing: int = 0,
        collections: int = 0,
        message: str = '',
        media_type: str = 'movie',
        total_owned: int = 0,
        gaps: list[dict] | None = None,
        source: str = '',
        server: str = '',
        provider: str | None = None,
        unchecked_count: int | None = None,
        archived_at: str | None = None,
    ) -> None:
        timestamp = archived_at or datetime.now(timezone.utc).isoformat()
        message = redact_sensitive_text(message)
        entry = {
            'timestamp': timestamp,
            'status': status,
            'library': ', '.join(libraries),  # joined label for the history table
            'libraries': list(libraries),
            'source': source,
            'server': server,
            'missing': missing,
            'collections': collections,
            'message': message,
            'mediaType': media_type,
            'provider': provider,
        }
        if media_type == 'episodes' and unchecked_count is not None:
            entry['checkedCount'] = total_owned
            entry['uncheckedCount'] = unchecked_count
        try:
            with _HISTORY_LOCK:
                history = ScheduleService._load_history()
                history.insert(0, entry)
                del history[ScheduleService.history_limit():]
                config_store.put(HISTORY_KEY, history)
        except OSError as e:
            logger.warning("Failed to persist scheduled scan history: %s", e)
        # Mirror into the unified scan history so the dashboard sees scheduled
        # runs alongside manual ones.
        if media_type == 'episodes' or archived_at is not None:
            return
        scan_history.record(
            media_type=media_type,
            libraries=list(libraries),
            total_owned=total_owned,
            missing=missing,
            status=status,
            trigger='scheduled',
            message=message,
            provider=provider,
            completed_at=timestamp,
            gaps=gaps,
        )

    @staticmethod
    def _load_history() -> list[dict]:
        with _HISTORY_LOCK:
            history = config_store.get(HISTORY_KEY)
            if isinstance(history, list):
                return list(history[:ScheduleService.history_limit()])
            legacy = config_store.get(LEGACY_LAST_RUN_KEY)
            if isinstance(legacy, dict):
                return [legacy]
            return []

    @staticmethod
    def history_limit() -> int:
        limit = config_store.get(HISTORY_LIMIT_KEY, DEFAULT_HISTORY_LIMIT)
        return limit if type(limit) is int and MIN_HISTORY_LIMIT <= limit <= MAX_HISTORY_LIMIT else DEFAULT_HISTORY_LIMIT

    @staticmethod
    def set_history_limit(limit: int) -> dict:
        if type(limit) is not int or not MIN_HISTORY_LIMIT <= limit <= MAX_HISTORY_LIMIT:
            raise ValueError(f'historyLimit must be a whole number between {MIN_HISTORY_LIMIT} and {MAX_HISTORY_LIMIT}')
        with _HISTORY_LOCK:
            # Read before changing the limit so increasing it cannot revive older
            # records left on disk by an interrupted earlier save.
            history = ScheduleService._load_history()[:limit]
            config_store.put(HISTORY_LIMIT_KEY, limit)
            config_store.put(HISTORY_KEY, history)
            return {'historyLimit': limit, 'run_history': [redact_text_field(entry, 'message') for entry in history]}

    # -- Job management --

    def _add_job(self, job_id: str, block: dict, func) -> None:
        trigger = _build_trigger(
            block.get('preset', ''),
            int(block.get('hour', DEFAULT_HOUR)),
            int(block.get('minute', DEFAULT_MINUTE)),
            block.get('dayOfWeek', DEFAULT_DOW),
            block.get('timezone'),
        )
        if trigger is None:
            return
        self._scheduler.add_job(func, trigger=trigger, id=job_id, replace_existing=True)

    def set_schedule(
        self,
        media_type: str,
        preset: str,
        libraries: list[str],
        source: str = 'plex',
        hour: int = DEFAULT_HOUR,
        minute: int = DEFAULT_MINUTE,
        day_of_week: str = DEFAULT_DOW,
        time_zone: str | None = None,
    ) -> bool:
        """Enable a per-media-type schedule with its own cadence and time."""
        jobs = self._scan_jobs()
        if media_type not in jobs or preset not in SCHEDULE_FREQUENCIES:
            return False
        libraries = [str(x) for x in (libraries or []) if x]
        if not libraries:
            return False
        try:
            hour = int(hour)
            minute = int(minute)
        except (TypeError, ValueError):
            return False
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return False
        if day_of_week not in DAY_NAMES:
            day_of_week = DEFAULT_DOW

        key = media_type
        cfg = self._load_config()
        # Older clients preserve the saved zone; legacy schedules keep the
        # server's zone until explicitly saved from a local-time-aware client.
        if time_zone is None:
            time_zone = cfg.get(key, {}).get('timezone') or str(get_localzone())
        try:
            if not isinstance(time_zone, str) or not time_zone:
                return False
            ZoneInfo(time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            return False
        # Preserve each existing job's server when saving the other schedule.
        for block in jobs:
            if cfg.get(block):
                cfg[block].setdefault('source', cfg.get('source', 'plex'))
        cfg['source'] = source
        cfg.setdefault('movie', {})
        cfg.setdefault('tv', {})
        cfg[key] = {
            'enabled': True, 'preset': preset, 'libraries': libraries, 'source': source,
            'hour': hour, 'minute': minute, 'dayOfWeek': day_of_week,
            'timezone': time_zone,
        }
        config_store.put('schedule', cfg)

        job_id, func = jobs[key]
        self._add_job(job_id, cfg[key], func)
        return True

    def disable_schedule(self, media_type: str) -> None:
        """Disable a single media type's schedule (leaves the other intact)."""
        key = media_type
        cfg = self._load_config()
        if isinstance(cfg.get(key), dict):
            cfg[key]['enabled'] = False
        config_store.put('schedule', cfg)
        try:
            self._scheduler.remove_job(self._scan_jobs()[key][0])
        except Exception:
            pass

    def get_schedule(self) -> dict:
        cfg = self._load_config()
        movie = cfg.get('movie', {})
        tv = cfg.get('tv', {})
        movie_job = self._scheduler.get_job(MOVIE_JOB_ID)
        tv_job = self._scheduler.get_job(TV_JOB_ID)
        history = [redact_text_field(entry, 'message') for entry in ScheduleService._load_history()]
        for entry in history:
            # Older episode runs saved the warning but still used the success status.
            message = entry.get('message')
            if entry.get('mediaType') == 'episodes' and entry.get('status') == 'success' and isinstance(message, str):
                warning = re.fullmatch(r'([1-9][0-9]*) shows could not be checked\.', message)
                if warning:
                    entry['status'] = 'partial'
                    entry['uncheckedCount'] = int(warning[1])

        movie_block = self._block_view(movie, movie_job)
        tv_block = self._block_view(tv, tv_job)

        episode_block = self._block_view(cfg.get('episodes', {}), self._scheduler.get_job(EPISODE_JOB_ID))
        blocks = (movie_block, tv_block, episode_block)
        # Earliest upcoming run for the dashboard summary.
        next_runs = [b['next_run'] for b in blocks if b['next_run']]
        next_run = min(next_runs) if next_runs else None
        active = next((block for block in blocks if block['enabled']), tv_block)

        return {
            'source': cfg.get('source', 'plex'),
            'movie': movie_block,
            'tv': tv_block,
            'episodes': episode_block,
            'last_run': history[0] if history else None,
            'run_history': history,
            'historyLimit': ScheduleService.history_limit(),
            'presets': dict(SCHEDULE_FREQUENCIES),
            'days': dict(DAY_NAMES),
            # Convenience fields for the dashboard.
            'enabled': any(block['enabled'] for block in blocks),
            'preset': next((block['preset'] for block in blocks if block['preset']), ''),
            'description': active['description'],
            'next_run': next_run,
        }

    @staticmethod
    def _block_view(block: dict, job) -> dict:
        """Shape a stored schedule block for the API, adding the resolved time
        fields and a human-readable description."""
        preset = block.get('preset', '')
        hour = int(block.get('hour', DEFAULT_HOUR))
        minute = int(block.get('minute', DEFAULT_MINUTE))
        day_of_week = block.get('dayOfWeek', DEFAULT_DOW)
        libraries = ScheduleService._block_libraries(block)
        return {
            'enabled': block.get('enabled', False),
            'preset': preset,
            'libraries': libraries,
            'library': ', '.join(libraries),  # legacy/joined label
            'hour': hour,
            'minute': minute,
            'dayOfWeek': day_of_week,
            'timezone': str(job.trigger.timezone) if job else block.get('timezone') or str(get_localzone()),
            'description': _describe(preset, hour, minute, day_of_week) if preset else '',
            'next_run': job.next_run_time.astimezone(timezone.utc).isoformat() if job else None,
        }
