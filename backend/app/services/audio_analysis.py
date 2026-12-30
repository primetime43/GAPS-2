"""Saved audio scan profiles and their last successful library snapshots."""
import json
import logging
import sqlite3
import threading
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pycountry

from app.services import audio_store, config_store
from app.services.audio_inventory import AUDIO_ITEM_LIMIT, AudioInventoryError, ItemAudioInventory, plex_items
from app.services import orphans
from app.services import storage_errors
from app.services.storage_errors import retry_read
from app.services.media_servers import legacy_server_scope, media_service_for, server_scope

logger = logging.getLogger(__name__)
PROFILES_KEY = 'audio_scan_profiles'
SOURCES = ('plex', 'jellyfin', 'emby')
LIBRARY_TYPES = {'movie': ('movie', 'movies'), 'tv': ('show', 'tvshows')}
MAX_QUEUED_SCANS = 16
MAX_RESULT_BYTES = None


def result_key(profile_id):
    return f'audio_scan_result_{profile_id}'


class AudioAnalysisError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.key = f'audio.error.{code}'

    @classmethod
    def failure(cls, error, operation, fallback='saved'):
        kind = storage_errors.report(operation, error, fallback)
        return cls(storage_errors.MESSAGES[kind], kind)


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

    def list_profiles(self, source, active, scope):
        profiles = self._profiles()
        saved = [self._public(profile) for profile in profiles.values() if profile['scope'] == scope]
        return saved, len(self._recoverable(profiles, source, active, scope))

    def _public(self, profile):
        private = ('scope', 'source', 'serverIdentity', 'recoveryRoot', 'recovered', 'snapshot')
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
                profile.pop('snapshot', None)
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
        from app.services.audio_pages import projection
        with self._lock:
            profiles = self._profiles()
            profile = self._profile(profiles, scope, profile_id)
            if profile_id in self._running:
                raise AudioAnalysisError('Wait for the scan to finish before deleting its configuration.', 'activeDelete')
            del profiles[profile_id]
            config_store.put(PROFILES_KEY, profiles)
            self.app.schedule_service.set_audio_schedule({'id': profile_id, 'schedule': None})
            config_store.remove(result_key(profile_id))
            self._errors.pop(profile_id, None)
        projection.retire(scope, profile_id)
        audio_store.remove_profile(scope, profile_id)

    @staticmethod
    def _exclusion_label(profile, key):
        if profile.get('snapshot'):
            try:
                return audio_store.label(profile, key)
            except (sqlite3.Error, OSError, ValueError) as error:
                raise AudioAnalysisError.failure(error, 'audio.exclusion') from error
        result = config_store.get(result_key(profile['id']))
        return exclusion_labels(result).get(key)

    def snapshot_profile(self, scope, profile_id, token):
        from app.services.audio_pages import generation
        with self._lock:
            profile = self._profile(self._profiles(), scope, profile_id)
            if not profile.get('snapshot') or generation(profile) != token:
                raise AudioAnalysisError('The saved scan has changed.', 'exclusionMissing')
            return profile

    @retry_read
    def status(self, scope, profile_id, summary=False, *, render_snapshot=None, paged=False, monitor=False):
        with self._lock:
            profile = self._profile(self._profiles(), scope, profile_id)
            progress = self._running.get(profile_id)
            error = self._errors.get(profile_id)
            status = {'progress': {key: value for key, value in progress.items()
                                   if key not in ('startedAt', 'committed', 'previousRun')} if progress else None,
                      'error': str(error) if error else None, 'errorKey': error.key if error else None,
                      # Pollers use completedAt as well as progress to request a fresh page.
                      # Publish the completion signal only after the writer is finished.
                      'lastRun': progress.get('previousRun') if summary and progress else profile.get('lastRun')}
            if not summary:
                if monitor and paged and progress and progress.get('trigger') == 'manual':
                    return dict(status, profile=self._public(profile), result=None)
                if profile.get('snapshot'):
                    try:
                        with audio_store.read(profile) as (result, rows):
                            status.update(profile=self._public(profile), result=result,
                                          languageLabels=language_options(result.pop('codes'), include_standard=False))
                            if paged:
                                from app.services.audio_pages import generation
                                result['rows'] = []
                                status['snapshotId'] = generation(profile)
                                return status
                            if render_snapshot:
                                return render_snapshot(status, rows)
                            result['rows'] = list(rows)
                            return status
                    except (sqlite3.Error, OSError, ValueError) as exc:
                        raise AudioAnalysisError.failure(exc, 'audio.status') from exc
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
            if 'snapshotId' in data:
                self.snapshot_profile(scope, profile_id, data['snapshotId'])
            if data['excluded']:
                label = self._exclusion_label(profile, key)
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
                'phase': 'queued', 'trigger': job[4], 'previousRun': profile.get('lastRun'),
            }
            self._errors.pop(profile_id, None)
            if self._worker_running:
                self._pending.append(job)
                return
            self._worker_running = True
            if not scheduled:
                try:
                    threading.Thread(target=self._drain, args=(job,), name='gaps-audio', daemon=True).start()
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

    def _record_run(self, profile_id, trigger, state, error_key=None, *, snapshot=None):
        profiles = self._profiles()
        profile = profiles.get(profile_id)
        if profile is None:
            if snapshot or profile_id in self._running:
                raise AudioAnalysisError('Scan configuration not found.', 'notFound')
            return
        if state == 'completed':
            if snapshot:
                profile['snapshot'] = snapshot
            else:
                profile.pop('snapshot', None)
        run = self._running.get(profile_id, {})
        profile['lastRun'] = {
            'trigger': trigger, 'status': state, 'startedAt': run.get('startedAt'),
            'completedAt': datetime.now(timezone.utc).isoformat(), 'errorKey': error_key,
        }
        config_store.put(PROFILES_KEY, profiles)
        return profile.get('snapshot')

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

    def _scan_audio(self, source, media, scope, profile_id, settings, snapshot):
        def check():
            self._check_cancelled(profile_id)
            if not self._same_server(media, source, scope):
                raise AudioAnalysisError('The active media server changed during the scan.', 'serverChanged')

        def update(**values):
            with self._lock:
                self._running[profile_id].update(values)

        def report_total(total):
            update(libraryItemsTotal=total)

        def provider_items(library):
            if source == 'plex':
                yield from plex_items(media, library, kind, report_total=report_total, check=check)
            else:
                pages = inventory.movie_pages if kind == 'movie' else inventory.episode_pages
                for rows, total in pages(library, audio_store.BATCH_SIZE, check):
                    report_total(total)
                    yield from rows

        def items(library):
            try:
                yield from provider_items(library)
            except (ScanCancelled, AudioAnalysisError):
                raise
            except Exception as error:
                # Attribute only inventory failures to the provider. Writes to
                # the snapshot happen in the caller, outside this generator.
                raise AudioAnalysisError.failure(error, 'audio.inventory', source) from error

        check()
        kind = settings['kind']
        inventory = None if source == 'plex' else ItemAudioInventory(source, media)
        libraries = settings['libraries']
        size = 0
        # Preserve the legacy byte accounting when an explicit limit is set.
        encode = json.dumps if MAX_RESULT_BYTES is not None else json.JSONEncoder(separators=(',', ':')).encode
        codes = set()
        for index, library in enumerate(libraries):
            check()
            start = snapshot.count
            update(library=library, processed=index, libraryItemsProcessed=0, libraryItemsTotal=None)
            batch = []
            for row in items(library):
                self._check_cancelled(profile_id)
                if AUDIO_ITEM_LIMIT is not None and snapshot.count + len(batch) >= AUDIO_ITEM_LIMIT:
                    raise AudioAnalysisError('Too many items to scan together. Select fewer libraries.', 'resultLimit')
                row.update(classify_versions(row.pop('versions'), settings))
                codes.update(row['languages'])
                codes.update(row['missing'])
                payload = encode(row)
                size += len(payload)
                if MAX_RESULT_BYTES is not None and size > MAX_RESULT_BYTES:
                    raise AudioAnalysisError('The scan result is too large. Select fewer libraries.', 'resultLimit')
                batch.append((row, payload))
                count = snapshot.count + len(batch)
                if len(batch) == audio_store.BATCH_SIZE:
                    snapshot.append(batch, index)
                    batch = []
                if source == 'plex' or not batch:
                    update(itemsProcessed=count, libraryItemsProcessed=count - start)
            if batch:
                snapshot.append(batch, index)
            update(itemsProcessed=snapshot.count, libraryItemsProcessed=snapshot.count - start,
                   libraryItemsTotal=snapshot.count - start, processed=index + 1)
        if inventory and kind == 'movie':
            update(phase='collections')
            inventory.store_collections(snapshot, audio_store.BATCH_SIZE, check)
            if MAX_RESULT_BYTES is not None:
                size += snapshot.collection_bytes()
        check()
        if MAX_RESULT_BYTES is not None and size > MAX_RESULT_BYTES:
            raise AudioAnalysisError('The scan result is too large. Select fewer libraries.', 'resultLimit')
        snapshot.finish({
            'completedAt': datetime.now(timezone.utc).isoformat(),
            'settings': settings, 'versionAware': True,
            'codes': sorted(codes),
            'collectionWarning': bool(inventory and inventory.collection_warning),
        })

    def _run(self, source, scope, profile_id, settings, trigger):
        media = media_service_for(self.app, source)
        outcome = 'failed'
        failure = None
        snapshot_id = None
        observation = None
        try:
            observation = orphans.begin(f'audio/{scope}/{profile_id}')
            self._check_cancelled(profile_id)
            with audio_store.build(scope, profile_id) as snapshot:
                self._scan_audio(source, media, scope, profile_id, settings, snapshot)
                snapshot_id = snapshot.run
                if observation:
                    missing = orphans.audio_missing(snapshot, observation, settings['libraries'])
            with self._lock:
                self._check_cancelled(profile_id)
                if not self._same_server(media, source, scope):
                    raise AudioAnalysisError('The active media server changed during the scan.', 'serverChanged')
                # Atomically publish the finished generation with its lastRun.
                self._record_run(profile_id, trigger, 'completed', snapshot=snapshot_id)
                outcome = 'completed'
                self._running[profile_id]['committed'] = True
                if observation and missing is not None:
                    orphans.publish(observation, snapshot_id, settings['libraries'], missing)
        except ScanCancelled:
            outcome = 'cancelled'
        except AudioAnalysisError as error:
            failure = error
        except AudioInventoryError as error:
            failure = AudioAnalysisError.failure(error, 'audio.inventory', source)
        except Exception as error:
            failure = AudioAnalysisError.failure(error, 'audio.scan')
        finally:
            recorded = False
            with self._lock:
                if profile_id in self._running:
                    try:
                        if self._running[profile_id]['cancelling'] and outcome != 'completed':
                            outcome, failure = 'cancelled', None
                        if failure and outcome != 'completed':
                            self._errors[profile_id] = failure
                        if outcome != 'completed':
                            snapshot_id = self._record_run(profile_id, trigger, outcome,
                                                           failure.key if failure else None)
                        recorded = True
                    except (OSError, sqlite3.Error, AudioAnalysisError) as error:
                        storage_errors.report('audio.outcome', error)
                    finally:
                        if not recorded:
                            self._running.pop(profile_id, None)
            if recorded:
                # Deleting the previous generation can take an exclusive SQLite
                # lock. Keep this profile busy, never the service-wide lock.
                try:
                    from app.services.audio_pages import projection
                    projection.retire(scope, profile_id, keep=snapshot_id)
                    audio_store.purge(scope, profile_id, keep=snapshot_id)
                finally:
                    with self._lock:
                        self._running.pop(profile_id, None)

    @staticmethod
    def _same_server(media, source, scope):
        active = media.get_active_server()
        return active is not None and server_scope(source, active, media) == scope


def exclusion_labels(result):
    labels = {}
    for row in result['rows'] if result else []:
        labels[f"item/{row['id']}"] = row['title']
        labels.update(audio_store.group_labels(row))
    return labels

