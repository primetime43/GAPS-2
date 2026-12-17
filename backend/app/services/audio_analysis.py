"""Saved audio scan profiles and their last successful library snapshots."""
import json
import logging
import threading
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pycountry

from app.services import config_store
from app.services.audio_inventory import AUDIO_ITEM_LIMIT, AudioInventoryError, ItemAudioInventory, plex_items
from app.services.media_servers import legacy_server_scope, media_service_for, server_scope

logger = logging.getLogger(__name__)
PROFILES_KEY = 'audio_scan_profiles'
SOURCES = ('plex', 'jellyfin', 'emby')
LIBRARY_TYPES = {'movie': ('movie', 'movies'), 'tv': ('show', 'tvshows')}
MAX_QUEUED_SCANS = 16
MAX_RESULT_BYTES = 32 * 1024 * 1024


def result_key(profile_id):
    return f'audio_scan_result_{profile_id}'


class AudioAnalysisError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.key = f'audio.error.{code}'


def language_code(value):
    """Treat ISO variants (fre/fra/fr) and regional tags as the same language."""
    if not isinstance(value, str) or len(value) > 80:
        return None
    return _language_code(value.strip().lower())


@lru_cache(maxsize=1024)
def _language_code(text):
    if not text or text in ('und', 'unknown', 'undefined', 'mul', 'zxx', 'mis', 'xx'):
        return None
    code = text.replace('_', '-').split('-', 1)[0]
    if len(code) == 2:
        language = pycountry.languages.get(alpha_2=code)
    elif len(code) == 3:
        language = pycountry.languages.get(alpha_3=code) or pycountry.languages.get(bibliographic=code)
    else:
        try:
            language = pycountry.languages.lookup(text)
        except LookupError:
            return None
    if language is None:
        return None
    return getattr(language, 'alpha_2', language.alpha_3)


def language_options(codes=(), query='', *, include_standard=True):
    extras = set(codes)
    query = query.strip().casefold()
    options = []
    for language in pycountry.languages:
        code = getattr(language, 'alpha_2', language.alpha_3)
        if not query and code not in extras and not (include_standard and hasattr(language, 'alpha_2')):
            continue
        if query and query not in language.name.casefold() and query != code:
            continue
        if language_code(code) is not None:
            options.append({'code': code, 'name': language.name})
    options.sort(key=lambda option: (not option['name'].casefold().startswith(query), option['name'].casefold()))
    return options[:30] if query else options


def normalize_profile(data, active):
    if not isinstance(data, dict):
        raise AudioAnalysisError('Invalid scan configuration.', 'configuration')
    name = data.get('name')
    kind = data.get('kind')
    if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 80
            or not isinstance(kind, str) or kind not in LIBRARY_TYPES):
        raise AudioAnalysisError('Enter a configuration name and select Movies or TV Shows.', 'name')
    libraries = data.get('libraries')
    available = {library['title'] for library in active.get('libraries') or []
                 if library.get('type') in LIBRARY_TYPES[kind]}
    if not isinstance(libraries, list) or not libraries or any(
            not isinstance(library, str) or library not in available for library in libraries):
        raise AudioAnalysisError('Select at least one available library of the chosen media type.', 'libraries')
    preferred_value = data.get('preferred')
    preferred = language_code(preferred_value)
    required = data.get('required', [])
    if ((preferred_value is not None and preferred_value != '' and not preferred)
            or not isinstance(required, list) or len(required) > 100):
        raise AudioAnalysisError('Select valid audio languages.', 'languages')
    codes = [language_code(language) for language in required]
    if any(code is None for code in codes):
        raise AudioAnalysisError('Select valid required audio languages.', 'languages')
    minimum = data.get('minimum', 1)
    multilingual = data.get('multilingual', False)
    if type(minimum) is not int or not 1 <= minimum <= 100 or type(multilingual) is not bool:
        raise AudioAnalysisError('Minimum distinct languages must be a whole number between 1 and 100.', 'minimum')
    schedule = data.get('schedule')
    if schedule is not None:
        if not isinstance(schedule, dict):
            raise AudioAnalysisError('Invalid schedule.', 'schedule')
        days = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
        preset, hour, minute, day, zone = (schedule.get(key) for key in ('preset', 'hour', 'minute', 'day', 'zone'))
        if (preset not in ('hourly', 'daily', 'weekly', 'biweekly', 'monthly')
                or type(hour) is not int or not 0 <= hour <= 23 or type(minute) is not int or not 0 <= minute <= 59
                or day not in days or not isinstance(zone, str) or not zone or len(zone) > 100):
            raise AudioAnalysisError('Choose a valid schedule, time, and timezone.', 'schedule')
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise AudioAnalysisError('Choose a valid IANA timezone.', 'timezone') from error
        schedule = {'preset': preset, 'hour': hour, 'minute': minute, 'day': day, 'zone': zone}
    return {'name': name.strip(), 'kind': kind, 'libraries': list(dict.fromkeys(libraries)),
            'preferred': preferred, 'required': sorted(set(codes)), 'minimum': minimum,
            'multilingual': multilingual, 'schedule': schedule}


def classify(streams, profile):
    codes = [language_code(stream) for stream in streams]
    languages = sorted({code for code in codes if code})
    unknown = None if languages and None not in codes else ('unspecified' if streams else 'unavailable')
    preferred = profile['preferred']
    missing = sorted((set(profile['required']) | ({preferred} if preferred else set())) - set(languages))
    minimum = max(profile['minimum'], 2 if profile['multilingual'] else 1)
    # A stream with unavailable metadata might satisfy the criteria. Report
    # positive observations, but only assert failure when the track set is known.
    definite = unknown is None
    compliant = len(languages) >= minimum and not missing
    status = 'compliant' if compliant else ('issues' if definite else 'undetermined')
    return {'languages': languages, 'unknown': unknown, 'status': status,
            'missing': missing if definite else [], 'missingPreferred': definite and preferred in missing,
            'belowMinimum': definite and len(languages) < minimum}


def classify_versions(versions, profile):
    """A title passes only if at least one playable version passes all rules."""
    if len(versions) <= 1:
        return classify(versions[0]['streams'] if versions else [], profile)
    reports = [dict(classify(version['streams'], profile), height=version.get('height')) for version in versions]
    statuses = {report['status'] for report in reports}
    status = ('compliant' if 'compliant' in statuses else
              'undetermined' if 'undetermined' in statuses else 'issues')
    unknown = {report['unknown'] for report in reports}
    return {
        'versions': reports, 'status': status,
        'languages': sorted({code for report in reports for code in report['languages']}),
        'unknown': 'unavailable' if 'unavailable' in unknown else 'unspecified' if 'unspecified' in unknown else None,
        'missing': sorted(set.intersection(*(set(report['missing']) for report in reports))),
        'missingPreferred': all(report['missingPreferred'] for report in reports),
        'belowMinimum': all(report['belowMinimum'] for report in reports),
    }


class ScanCancelled(Exception):
    pass


class AudioAnalysisService:
    def __init__(self, app):
        self.app = app
        self._lock = threading.RLock()
        self._running = {}
        self._pending = deque()
        self._worker_running = False
        self._errors = {}

    def _profiles(self):
        return config_store.get(PROFILES_KEY, {})

    def list_profiles(self, scope):
        return [self._public(profile) for profile in self._profiles().values() if profile['scope'] == scope]

    def _public(self, profile):
        private = ('scope', 'source', 'serverIdentity', 'recoveryRoot', 'recovered')
        public = {key: value for key, value in profile.items() if key not in private}
        public['nextRunAt'] = self.app.schedule_service.next_audio_run(profile['id']) if profile['schedule'] else None
        return public

    @staticmethod
    def _recoverable(profiles, source, active, scope):
        identity = legacy_server_scope(source, active)
        if scope == identity:
            return ()
        existing = {profile.get('recoveryRoot', profile['id']) for profile in profiles.values()
                    if profile['scope'] == scope}
        candidates = {}
        for profile in profiles.values():
            root = profile.get('recoveryRoot', profile['id'])
            if (root in existing or profile['source'] != source or profile.get('recovered')
                    or profile.get('serverIdentity', profile['scope']) != identity):
                continue
            try:
                settings = normalize_profile(profile, active)
            except AudioAnalysisError:
                continue
            candidates[root] = (profile, settings)
        return candidates.values()

    def remember_connection(self, source):
        """Attach a server identity to previously saved profiles while their account is active."""
        media = media_service_for(self.app, source)
        active = media.get_active_server()
        if not active or not active.get('server'):
            return
        scope = server_scope(source, active, media)
        identity = legacy_server_scope(source, active)
        if scope == identity or media.get_active_server() is not active:
            return
        with self._lock:
            profiles = self._profiles()
            scoped = [profile for profile in profiles.values()
                      if profile['scope'] == scope and not profile.get('serverIdentity')]
            if scoped:
                for profile in scoped:
                    profile['serverIdentity'] = identity
                config_store.put(PROFILES_KEY, profiles)

    def recoverable_count(self, source, active, scope):
        return len(self._recoverable(self._profiles(), source, active, scope))

    def recover(self, source, active, scope):
        with self._lock:
            profiles = self._profiles()
            candidates = list(self._recoverable(profiles, source, active, scope))
            identity = legacy_server_scope(source, active)
            names = {profile['name'].casefold() for profile in profiles.values() if profile['scope'] == scope}
            copies = []
            for old, settings in candidates:
                name = settings['name']
                index = 2
                while name.casefold() in names:
                    suffix = f' ({index})'
                    name = settings['name'][:80 - len(suffix)] + suffix
                    index += 1
                names.add(name.casefold())
                profile = {**settings, 'name': name, 'id': uuid4().hex,
                           'scope': scope, 'source': source, 'exclusions': {}, 'serverIdentity': identity,
                           'recoveryRoot': old.get('recoveryRoot', old['id'])}
                legacy_id = None
                if old['scope'] == identity:
                    old['recovered'] = True
                    legacy_id = old['id']
                profiles[profile['id']] = profile
                copies.append((legacy_id, profile))
            if copies:
                config_store.put(PROFILES_KEY, profiles)
            for legacy_id, profile in copies:
                if legacy_id:
                    self.app.schedule_service.set_audio_schedule({'id': legacy_id, 'schedule': None})
                if profile['schedule']:
                    self.app.schedule_service.set_audio_schedule(profile)
            return [self._public(profile) for _, profile in copies]

    def scheduled_profiles(self):
        return [profile for profile in self._profiles().values() if profile['schedule'] and not profile.get('recovered')]

    @staticmethod
    def _profile(profiles, scope, profile_id):
        profile = profiles.get(profile_id)
        if profile is None or profile['scope'] != scope:
            raise AudioAnalysisError('Scan configuration not found.', 'notFound')
        return profile

    def save(self, source, active, data, profile_id=None):
        scope = server_scope(source, active, media_service_for(self.app, source))
        identity = legacy_server_scope(source, active)
        changes = normalize_profile(data, active)
        with self._lock:
            profiles = self._profiles()
            if profile_id:
                profile = self._profile(profiles, scope, profile_id)
                if profile['kind'] != changes['kind']:
                    raise AudioAnalysisError('Create a separate configuration for a different media type.', 'mediaType')
            name = changes['name'].casefold()
            if any(existing['scope'] == scope and existing['id'] != profile_id
                   and existing['name'].strip().casefold() == name for existing in profiles.values()):
                raise AudioAnalysisError('A scan configuration with this name already exists.', 'duplicateName')
            if not profile_id:
                profile_id = uuid4().hex
                profile = {'id': profile_id, 'scope': scope, 'source': source, 'exclusions': {}}
            updated = {**profile, **changes}
            if scope != identity:
                updated['serverIdentity'] = identity
            profiles[profile_id] = updated
            config_store.put(PROFILES_KEY, profiles)
            if profile.get('schedule') != updated['schedule']:
                self.app.schedule_service.set_audio_schedule(updated)
            return self._public(updated)

    def delete(self, scope, profile_id):
        with self._lock:
            profiles = self._profiles()
            self._profile(profiles, scope, profile_id)
            if profile_id in self._running:
                raise AudioAnalysisError('Wait for the scan to finish before deleting its configuration.', 'activeDelete')
            del profiles[profile_id]
            config_store.put(PROFILES_KEY, profiles)
            self.app.schedule_service.set_audio_schedule({'id': profile_id, 'schedule': None})
            config_store.remove(result_key(profile_id))
            self._errors.pop(profile_id, None)

    def status(self, scope, profile_id, summary=False):
        with self._lock:
            profile = self._profile(self._profiles(), scope, profile_id)
            progress = self._running.get(profile_id)
            error = self._errors.get(profile_id)
            status = {'progress': {key: value for key, value in progress.items()
                                   if key not in ('startedAt', 'committed')} if progress else None,
                      'error': str(error) if error else None, 'errorKey': error.key if error else None,
                      'lastRun': profile.get('lastRun')}
            if not summary:
                result = config_store.get(result_key(profile_id))
                codes = {code for row in result['rows'] for code in (*row['languages'], *row['missing'])} if result else set()
                status.update(profile=self._public(profile), result=result,
                              languageLabels=language_options(codes, include_standard=False))
            return status

    def exclude(self, scope, profile_id, data):
        if not isinstance(data, dict) or type(data.get('excluded')) is not bool:
            raise AudioAnalysisError('Invalid exclusion.', 'exclusion')
        key = data.get('key')
        if not isinstance(key, str) or len(key) > 1024:
            raise AudioAnalysisError('Invalid exclusion.', 'exclusion')
        with self._lock:
            profiles = self._profiles()
            profile = self._profile(profiles, scope, profile_id)
            if data['excluded']:
                label = exclusion_labels(config_store.get(result_key(profile_id))).get(key)
                if label is None:
                    raise AudioAnalysisError('The selected item is no longer in the scan results.', 'exclusionMissing')
                profile['exclusions'][key] = label
            else:
                profile['exclusions'].pop(key, None)
            config_store.put(PROFILES_KEY, profiles)
            return profile['exclusions']

    def start(self, source, active, profile_id, *, scheduled=False):
        scope = server_scope(source, active, media_service_for(self.app, source))
        with self._lock:
            profile = self._profile(self._profiles(), scope, profile_id)
            if profile_id in self._running:
                raise AudioAnalysisError('This configuration already has a scan in progress.', 'alreadyRunning')
            if len(self._pending) >= MAX_QUEUED_SCANS:
                raise AudioAnalysisError('The audio scan queue is full.', 'queueFull')
            settings = normalize_profile(profile, active)
            job = (source, scope, profile_id, settings, 'scheduled' if scheduled else 'manual')
            self._running[profile_id] = {
                'startedAt': None, 'processed': 0,
                'total': len(settings['libraries']), 'library': '', 'itemsProcessed': 0,
                'libraryItemsProcessed': 0, 'libraryItemsTotal': None, 'cancelling': False,
                'phase': 'queued',
            }
            self._errors.pop(profile_id, None)
            if self._worker_running:
                self._pending.append(job)
                return
            self._worker_running = True
            if not scheduled:
                try:
                    threading.Thread(target=self._drain, args=(job,), daemon=True).start()
                except RuntimeError:
                    self._worker_running = False
                    self._running.pop(profile_id, None)
                    raise AudioAnalysisError('Could not start the audio scan.', 'start') from None
                return
        self._drain(job)

    def _drain(self, job):
        while job is not None:
            with self._lock:
                self._running[job[2]].update(phase='library', startedAt=datetime.now(timezone.utc).isoformat())
            self._run(*job)
            with self._lock:
                job = self._pending.popleft() if self._pending else None
                if job is None:
                    self._worker_running = False

    def cancel(self, scope, profile_id):
        with self._lock:
            self._profile(self._profiles(), scope, profile_id)
            progress = self._running.get(profile_id)
            if progress and not progress.get('committed'):
                queued = next((job for job in self._pending if job[2] == profile_id), None)
                if queued:
                    self._record_run(profile_id, queued[4], 'cancelled')
                    self._pending.remove(queued)
                    self._running.pop(profile_id)
                    return
                progress['cancelling'] = True

    def _check_cancelled(self, profile_id):
        with self._lock:
            if self._running[profile_id]['cancelling']:
                raise ScanCancelled()

    def _record_run(self, profile_id, trigger, state, error_key=None):
        profiles = self._profiles()
        profile = profiles.get(profile_id)
        if profile is None:
            return
        run = self._running.get(profile_id, {})
        profile['lastRun'] = {
            'trigger': trigger, 'status': state, 'startedAt': run.get('startedAt'),
            'completedAt': datetime.now(timezone.utc).isoformat(), 'errorKey': error_key,
        }
        config_store.put(PROFILES_KEY, profiles)

    def run_scheduled(self, profile_id):
        profile = self._profiles().get(profile_id)
        if not profile or not profile['schedule'] or profile.get('recovered'):
            return
        source = profile['source']
        media = media_service_for(self.app, source)
        active = media.get_active_server()
        if active and server_scope(source, active, media) == profile['scope']:
            try:
                self.start(source, active, profile_id, scheduled=True)
            except AudioAnalysisError as error:
                logger.warning('Scheduled audio scan skipped: %s', error)
                with self._lock:
                    if profile_id not in self._running:
                        self._record_run(profile_id, 'scheduled', 'skipped', error.key)
        else:
            with self._lock:
                if profile_id not in self._running:
                    self._record_run(profile_id, 'scheduled', 'skipped', 'audio.error.connect')

    def _run(self, source, scope, profile_id, settings, trigger):
        media = media_service_for(self.app, source)
        rows = []
        kind = settings['kind']
        outcome = 'failed'
        failure = None
        bytes_written = 0

        def report_total(total):
            with self._lock:
                self._check_cancelled(profile_id)
                self._running[profile_id]['libraryItemsTotal'] = total

        try:
            self._check_cancelled(profile_id)
            inventory = None if source == 'plex' else ItemAudioInventory(source, media, kind == 'movie')
            for index, library in enumerate(settings['libraries']):
                with self._lock:
                    self._check_cancelled(profile_id)
                    self._running[profile_id].update(processed=index, library=library,
                                                     libraryItemsProcessed=0, libraryItemsTotal=None)
                if not self._same_server(media, source, scope):
                    raise AudioAnalysisError('The active media server changed during the scan.', 'serverChanged')
                items = (plex_items(media, library, kind, report_total=report_total) if inventory is None
                         else inventory.library_items(library, kind, report_total=report_total))
                for row in items:
                    self._check_cancelled(profile_id)
                    if len(rows) >= AUDIO_ITEM_LIMIT:
                        raise AudioAnalysisError('Too many items to scan together. Select fewer libraries.', 'resultLimit')
                    row.update(classify_versions(row.pop('versions'), settings))
                    bytes_written += len(json.dumps(row, ensure_ascii=True))
                    if bytes_written > MAX_RESULT_BYTES:
                        raise AudioAnalysisError('The scan result is too large. Select fewer libraries.', 'resultLimit')
                    rows.append(row)
                    with self._lock:
                        progress = self._running[profile_id]
                        progress['itemsProcessed'] = len(rows)
                        progress['libraryItemsProcessed'] += 1
            if inventory and kind == 'movie':
                with self._lock:
                    self._check_cancelled(profile_id)
                    self._running[profile_id].update(phase='collections', processed=len(settings['libraries']))
                inventory.load_collections({row['id'] for row in rows},
                                           check_cancelled=lambda: self._check_cancelled(profile_id))
                for row in rows:
                    row['collections'] = inventory.collections.get(row['id'], [])
                    bytes_written += len(json.dumps(row['collections'], ensure_ascii=True))
                    if bytes_written > MAX_RESULT_BYTES:
                        raise AudioAnalysisError('The scan result is too large. Select fewer libraries.', 'resultLimit')
            if not self._same_server(media, source, scope):
                raise AudioAnalysisError('The active media server changed during the scan.', 'serverChanged')
            result = {
                'completedAt': datetime.now(timezone.utc).isoformat(),
                'settings': settings, 'rows': rows, 'versionAware': True,
                'collectionWarning': bool(inventory and inventory.collection_warning),
            }
            with self._lock:
                self._check_cancelled(profile_id)
                config_store.put(result_key(profile_id), result)
                outcome = 'completed'
                self._running[profile_id]['committed'] = True
        except ScanCancelled:
            outcome = 'cancelled'
        except AudioAnalysisError as error:
            failure = error
        except AudioInventoryError as error:
            failure = AudioAnalysisError(str(error), 'read')
        except Exception as error:
            # Provider exceptions may contain credentials or private server URLs.
            logger.warning('Audio scan failed (%s).', type(error).__name__)
            failure = AudioAnalysisError('Could not read the selected media libraries. Check the server connection.', 'read')
        finally:
            with self._lock:
                if profile_id in self._running:
                    try:
                        if self._running[profile_id]['cancelling'] and outcome != 'completed':
                            outcome, failure = 'cancelled', None
                        if failure and outcome != 'completed':
                            self._errors[profile_id] = failure
                        self._record_run(profile_id, trigger, outcome, failure.key if failure and outcome != 'completed' else None)
                    except OSError:
                        logger.warning('Could not store audio scan outcome.')
                    finally:
                        self._running.pop(profile_id, None)

    @staticmethod
    def _same_server(media, source, scope):
        active = media.get_active_server()
        return active is not None and server_scope(source, active, media) == scope


def exclusion_labels(result):
    labels = {}
    for row in result['rows'] if result else []:
        labels[f"item/{row['id']}"] = row['title']
        for collection in row['collections']:
            labels[f"collection/{collection['id']}"] = collection['name']
        if row['seriesId']:
            series = row['seriesTitle'] or ''
            show_key = f"show/{row['seriesId']}"
            labels[show_key] = series
            season = row['season']
            labels[f"{show_key}/season/{season if season is not None else 'unknown'}"] = series
    return labels

