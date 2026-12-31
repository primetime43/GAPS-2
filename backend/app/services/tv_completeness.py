import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone

from app.services import config_store, episode_pages, episode_store, movie_store, orphans
from app.services.media_servers import server_scope
from app.services.redaction import redact_sensitive_text
from app.services.tmdb_service import TmdbEpisodeMetadataError

logger = logging.getLogger(__name__)
RESULTS_KEY = 'tv_completeness_results'
EXCLUSIONS_KEY = 'tv_completeness_exclusions'


class CompletenessError(Exception):
    pass


def exclusion_key(tmdb_id, season=None, episode=None):
    return '/'.join(str(number) for number in (tmdb_id, season, episode) if number is not None)


def aired_episodes(episodes, today):
    for episode in episodes:
        try:
            air_date = date.fromisoformat(episode.get('air_date') or '')
        except (TypeError, ValueError):
            continue
        number = episode.get('episode_number')
        if air_date <= today and type(number) is int:
            yield {'number': number, 'name': episode.get('name') or '', 'airDate': air_date.isoformat()}


def _visible(shows, exclusions):
    for show in shows:
        tmdb_id = show['tmdbId']
        if exclusion_key(tmdb_id) in exclusions:
            continue
        seasons = []
        missing_count = 0
        affected_seasons = 0
        for season in show['seasons']:
            number = season['number']
            season_excluded = exclusion_key(tmdb_id, number) in exclusions
            episodes = [ep for ep in season['episodes']
                        if ep.get('owned') or (not season_excluded
                                               and exclusion_key(tmdb_id, number, ep['number']) not in exclusions)]
            if episodes:
                season_missing = sum(not episode.get('owned', False) for episode in episodes)
                seasons.append({**season, 'episodes': episodes, 'missingCount': season_missing})
                missing_count += season_missing
                affected_seasons += int(season_missing > 0)
        if missing_count:
            yield {**show, 'seasons': seasons, 'missingEpisodeCount': missing_count,
                   'affectedSeasonCount': affected_seasons}


def visible_results(result, exclusions):
    if result is None:
        return None
    if isinstance(result['shows'], movie_store.Rows) and not exclusions:
        return result
    selected = _visible(result['shows'], exclusions)
    if isinstance(result['shows'], movie_store.Rows):
        ids = movie_store.IdSet()

        def counted():
            for batch in movie_store.batches(selected, 16):
                ids.update(row['tmdbId'] for row in batch)
                yield from batch

        shows = movie_store.Rows.from_encoded((movie_store._encode(row),) for row in counted())
        count = len(ids)
    else:
        shows = list(selected)
        count = len({row['tmdbId'] for row in shows})
    return {**result, 'shows': shows, 'incompleteCount': count}


def _saved(scope):
    current = config_store.get(f'{RESULTS_KEY}_{scope}')
    if current is None:
        return config_store.get(RESULTS_KEY, {}).get(scope)
    return current


def _exclusion_details(result, exclusions):
    if not exclusions:
        return []
    wanted = {entry['tmdbId'] for entry in exclusions}
    episodes = {(e['tmdbId'], e['season'], e['episode']): None for e in exclusions if e['episode'] is not None}
    shows = {}
    for show in (result or {}).get('shows', []):
        key = show['tmdbId']
        if key not in wanted:
            continue
        info = shows.setdefault(key, dict(year=show.get('year'), posterUrl=None, libraries={}))
        if show.get('library'):
            info['libraries'][show['library']] = None
        if not info['posterUrl'] and show.get('posterUrl'):
            info['posterUrl'] = show['posterUrl']
        if episodes:
            for season in show['seasons']:
                for ep in season['episodes']:
                    target = (key, season['number'], ep['number'])
                    if target in episodes and episodes[target] is None:
                        episodes[target] = ep
    details = []
    for exclusion in exclusions:
        entry = dict(exclusion)
        info = shows.get(entry['tmdbId'])
        if info:
            entry.update(year=info['year'], posterUrl=info['posterUrl'], library=', '.join(info['libraries']))
            episode = episodes.get((entry['tmdbId'], entry['season'], entry['episode']))
            if episode:
                entry.update(episodeName=episode.get('name'), airDate=episode.get('airDate'))
        details.append(entry)
    return details


class _Cancelled(Exception):
    pass


class _EpisodeRun:
    def __init__(self, manual, libraries):
        self.libraries = list(libraries)
        self.id = uuid.uuid4().hex
        self.manual = manual
        self.stop = threading.Event()
        self.finishing = False

    def check(self):
        if self.stop.is_set():
            raise _Cancelled()


class TvCompletenessService:
    def __init__(self, tmdb):
        self._tmdb = tmdb
        self._lock = threading.Lock()
        self.pages = episode_pages.Pages()
        self._running = {}
        self._cancelled = {}
        self._errors = {}
        self._progress = {}

    def _begin(self, scope, libraries, *, manual=False):
        if not self._tmdb.api_key:
            raise CompletenessError('Configure TMDB before scanning for missing episodes.')
        with self._lock:
            if scope in self._running:
                raise CompletenessError('An episode scan is already running for this server.')
            self._running[scope] = _EpisodeRun(manual, libraries)
            self._cancelled.pop(scope, None)
            self._errors.pop(scope, None)
            self._progress[scope] = {'processed': 0, 'total': 0, 'currentShow': ''}

    def start(self, source, media, active, libraries):
        scope = server_scope(source, active, media)
        self._begin(scope, libraries, manual=True)
        worker = threading.Thread(target=self._run, args=(source, scope, media, active, libraries),
                                  name='gaps-episodes', daemon=True)
        try:
            worker.start()
        except RuntimeError:
            with self._lock:
                self._running.pop(scope, None)
            raise

    def run_scheduled(self, source, media, active, libraries):
        scope = server_scope(source, active, media)
        self._begin(scope, libraries)
        result, error = self._run(source, scope, media, active, libraries)
        if result is None and error is None:
            # The scheduler records a skipped run and sends no success notification.
            raise CompletenessError('Episode scan cancelled.')
        return result, error

    def cancel(self, scope, run_id):
        # A delayed request from another tab must never stop a subsequent scan.
        with self._lock:
            run = self._running.get(scope)
            if not run or run.id != run_id or run.finishing:
                return False
            run.stop.set()
            return True

    def _status_locked(self, scope):
        run = self._running.get(scope)
        status = dict(scanning=bool(run), error=self._errors.get(scope),
                      progress=self._progress.get(scope))
        if run:
            status.update(runId=run.id, cancelling=run.stop.is_set(), activeLibraries=run.libraries)
        elif scope in self._cancelled:
            status['cancelledRunId'] = self._cancelled[scope]
        return status

    def summary(self, scope):
        # A returning tab needs neither an episode projection nor exclusion details.
        with self._lock:
            if scope in self._running:
                return {'scanning': True}
            return {'scanning': False, 'completedAt': (_saved(scope) or {}).get('completedAt')}

    def manual_progress(self, scope):
        # A manual scan replaces the page with progress. Don't load saved
        # results, indexes or exclusions just to poll the running job.
        with self._lock:
            run = self._running.get(scope)
            if run and run.manual:
                return dict(self._status_locked(scope), manual=True, result=None, exclusions=[])

    def snapshot(self, scope):
        with self._lock:
            exclusions = config_store.episode_rules(scope)
            result = _saved(scope)
            status = self._status_locked(scope)
        return status, result, exclusions

    def status(self, scope):
        status, result, exclusions = self.snapshot(scope)
        status['result'] = visible_results(result, exclusions)
        status['exclusions'] = _exclusion_details(result, exclusions.values())
        return status

    def set_exclusion(self, scope, tmdb_id, season, episode, exclude, expected=None):
        key = exclusion_key(tmdb_id, season, episode)
        with self._lock:
            exclusions = config_store.episode_rules(scope)
            rule = None
            result = _saved(scope) if exclude or expected is not None else None
            if expected is not None and expected != episode_pages.version(scope, result, exclusions):
                raise episode_pages.Expired
            if exclude:
                result = result or {}
                for show in result.get('shows', []):
                    if show['tmdbId'] != tmdb_id:
                        continue
                    if season is None or any(
                        entry['number'] == season and
                        any(not ep.get('owned') and (episode is None or ep['number'] == episode)
                            for ep in entry['episodes'])
                        for entry in show['seasons']
                    ):
                        rule = {'tmdbId': tmdb_id, 'name': show['name'],
                                'season': season, 'episode': episode}
                        break
                else:
                    raise CompletenessError('That show, season, or episode is no longer in the scan results.')
            if not config_store.update_episode_rule(scope, exclusions, key, rule):
                raise episode_pages.Expired
        return self.status(scope) if expected is None else None

    def _run(self, source, scope, media, active, libraries):
        run = self._running[scope]
        try:
            run.check()
            observation = orphans.begin('episodes/' + scope)
            result = self._scan(scope, media, active, libraries)
            run.check()
            missing = result.pop('_absent', None)
            current = media.get_active_server()
            if not current or server_scope(source, current, media) != scope:
                raise CompletenessError('The active media server changed during the scan.')
            with self._lock:
                # The final cancellation check and publication share the same lock.
                run.check()
                run.finishing = True
                exclusions = config_store.episode_rules(scope)
                visible = visible_results(result, exclusions)
                config_store.put(f'{RESULTS_KEY}_{scope}', result)
                if observation and missing is not None:
                    orphans.publish(observation, result['completedAt'], libraries, missing)
                return visible, None
        except _Cancelled:
            return None, None
        except Exception as error:
            with self._lock:
                if run.stop.is_set():
                    return None, None
                run.finishing = True
            # HTTP exception messages can include upstream URLs with credentials.
            message = str(error) if isinstance(error, CompletenessError) else 'Could not finish the episode scan. Check the media server and TMDB connections.'
            logger.warning('TV completeness scan failed (%s)', type(error).__name__)
            with self._lock:
                self._errors[scope] = message
            return None, message
        finally:
            with self._lock:
                self._running.pop(scope, None)
                if run.stop.is_set():
                    self._cancelled[scope] = run.id
                    self._progress.pop(scope, None)

    def _scan(self, scope, media, active, libraries):
        with closing(movie_store.workspace()) as db:
            check = self._running[scope].check
            catalog = episode_store.Catalog(db, check=check)
            complete = True
            for library in libraries:
                check()
                inventory, error = media.get_show_inventory(library, refresh=True, cache_result=False)
                check()
                if error:
                    raise CompletenessError(f'Could not load shows in "{library}".')
                _, error = media.get_library_episodes(library, sink=catalog)
                check()
                if error:
                    raise CompletenessError(f'Could not load episodes in "{library}".')
                if not catalog.library(library, inventory['shows'], self._tmdb.resolve_tv_tmdb_id):
                    # A successful empty inventory can mean an unmounted volume.
                    # Still process and publish results from the other libraries.
                    complete = False
                del inventory
            result = self._compare(scope, catalog, media, active, libraries)
            check()
            rules = config_store.episode_rules(scope)
            if (rules and complete and result['checkedCount'] > 0 and not result['uncheckedCount']
                    and config_store.exclusion_token()):
                previous = {library['title'] for library in active.get('libraries', [])
                            if library.get('type') in ('show', 'tvshows')}
                if previous and previous.issubset(libraries) and orphans.allow('episodes/' + scope, libraries):
                    absent_ids = {rule['tmdbId'] for rule in rules.values()}
                    absent_ids.difference_update(catalog.ids())
                    result['_absent'] = {key for key, rule in rules.items() if rule['tmdbId'] in absent_ids}
            return result

    def _compare(self, scope, catalog, media, active, libraries):
        check = self._running[scope].check
        db = catalog.db
        today = date.today()
        total = db.execute('SELECT count(*) FROM titles').fetchone()[0]
        with self._lock:
            self._progress[scope] = {'processed': 0, 'total': total, 'currentShow': ''}
        checked = processed = incomplete = 0
        empty = episode_store.Ownership(())
        with ThreadPoolExecutor(max_workers=5) as pool:
            # Keep provider concurrency but never queue the complete library.
            for keys in movie_store.batches(catalog.ids(), 16):
                check()
                responses = list(pool.map(lambda key: self._aired_catalog(key, today, check), keys))
                check()
                editions, ownership = catalog.page(keys)
                with db:
                    for key, (metadata, failure, season) in zip(keys, responses):
                        check()
                        processed += 1
                        records = editions[key]
                        name = records[0][1]
                        with self._lock:
                            self._progress[scope] = {
                                'processed': processed, 'total': total, 'currentShow': name,
                            }
                        if metadata is None:
                            catalog.skip(key)
                            detail = f'{name} (TMDB {key}) · {", ".join(row[0] for row in records)}'
                            if season is not None:
                                detail += f' · Season {season}'
                            message = redact_sensitive_text(f'{detail} · {failure}')
                            db.execute('INSERT INTO failures VALUES (?)', (message,))
                            continue
                        checked += 1
                        found = False
                        for library, label, year in records:
                            owned = ownership.get((key, library), empty)
                            seasons = self._episode_seasons(metadata['seasons'], owned)
                            missing = sum(s['missingCount'] for s in seasons)
                            if missing:
                                found = True
                                catalog.add({
                                    'tmdbId': key, 'name': metadata['name'] or label, 'year': year,
                                    'posterUrl': metadata['posterUrl'], 'library': library, 'seasons': seasons,
                                    'missingEpisodeCount': missing,
                                    'affectedSeasonCount': sum(s['missingCount'] > 0 for s in seasons),
                                })
                        incomplete += int(found)
                del responses
        if media.get_active_server() is not active:
            raise CompletenessError('The media server connection changed during the scan. Run it again.')
        count = db.execute('SELECT count(*) FROM unchecked').fetchone()[0]
        if not checked and count:
            label = 'show' if count == 1 else 'shows'
            message = f'The episode scan could not verify any shows. {count} {label} could not be checked.'
            failures = db.execute('SELECT count(*) FROM failures').fetchone()[0]
            if failures:
                message += ' ' + '; '.join(r[0] for r in db.execute('SELECT detail FROM failures ORDER BY rowid LIMIT 5'))
                if failures > 5:
                    message += f' (+{failures - 5} more)'
            raise CompletenessError(message)
        return {
            'libraries': libraries,
            'checkedCount': checked,
            'uncheckedCount': count,
            'uncheckedDetails': movie_store.Rows(r[0] for r in db.execute('SELECT detail FROM failures ORDER BY rowid')),
            'completedAt': datetime.now(timezone.utc).isoformat(),
            'includesOwnedEpisodes': True,
            'incompleteCount': incomplete,
            'shows': catalog.ordered(),
        }

    def _aired_catalog(self, tmdb_id, today, check):
        check()
        season = None
        try:
            metadata = self._tmdb.get_tv_scan_metadata(tmdb_id)
            if metadata is None:
                return None, TmdbEpisodeMetadataError('HTTP 404', 404), None
            seasons = {}
            for season in metadata['seasons']:
                check()
                episodes = self._tmdb.get_tv_season_episodes(tmdb_id, season)
                seasons[season] = list(aired_episodes(episodes, today))
        except TmdbEpisodeMetadataError as error:
            if error.status in (401, 403):
                raise CompletenessError(f'TMDB denied the episode scan ({error}). Check the TMDB configuration.') from None
            return None, error, season
        return {**metadata, 'seasons': seasons}, None, None

    @staticmethod
    def _episode_seasons(seasons, owned):
        result = []
        for season, episodes in seasons.items():
            if not episodes:
                continue
            rows = [{**ep, 'owned': (season, ep['number']) in owned} for ep in episodes]
            result.append({
                'number': season, 'wholeSeason': season not in owned.seasons,
                'episodes': rows, 'missingCount': sum(not ep['owned'] for ep in rows),
            })
        return result
