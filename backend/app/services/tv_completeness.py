import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone

from app.services import config_store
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


def visible_results(result, exclusions):
    if result is None:
        return None
    shows = []
    for show in result['shows']:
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
            shows.append({**show, 'seasons': seasons, 'missingEpisodeCount': missing_count,
                          'affectedSeasonCount': affected_seasons})
    return {**result, 'shows': shows, 'incompleteCount': len({show['tmdbId'] for show in shows})}


def _exclusion_details(result, exclusions):
    if not exclusions:
        return []
    shows = {}
    for show in (result or {}).get('shows', []):
        shows.setdefault(show['tmdbId'], []).append(show)
    details = []
    for exclusion in exclusions:
        entry = dict(exclusion)
        show_rows = shows.get(entry['tmdbId'], [])
        if show_rows:
            entry.update(
                year=show_rows[0].get('year'),
                posterUrl=next((show['posterUrl'] for show in show_rows if show.get('posterUrl')), None),
                library=', '.join(dict.fromkeys(show['library'] for show in show_rows if show.get('library'))),
            )
            if entry['episode'] is not None:
                episode = next((episode for show in show_rows for season in show['seasons']
                                if season['number'] == entry['season'] for episode in season['episodes']
                                if episode['number'] == entry['episode']), None)
                if episode:
                    entry.update(episodeName=episode.get('name'), airDate=episode.get('airDate'))
        details.append(entry)
    return details


class TvCompletenessService:
    def __init__(self, tmdb):
        self._tmdb = tmdb
        self._lock = threading.Lock()
        self._running = set()
        self._errors = {}
        self._progress = {}

    def _begin(self, scope):
        if not self._tmdb.api_key:
            raise CompletenessError('Configure TMDB before scanning for missing episodes.')
        with self._lock:
            if scope in self._running:
                raise CompletenessError('An episode scan is already running for this server.')
            self._running.add(scope)
            self._errors.pop(scope, None)
            self._progress[scope] = {'processed': 0, 'total': 0, 'currentShow': ''}

    def start(self, source, media, active, libraries):
        scope = server_scope(source, active, media)
        self._begin(scope)
        worker = threading.Thread(target=self._run, args=(source, scope, media, active, libraries), daemon=True)
        try:
            worker.start()
        except RuntimeError:
            with self._lock:
                self._running.discard(scope)
            raise

    def run_scheduled(self, source, media, active, libraries):
        scope = server_scope(source, active, media)
        self._begin(scope)
        return self._run(source, scope, media, active, libraries)

    def status(self, scope):
        with self._lock:
            exclusions = config_store.get(EXCLUSIONS_KEY, {}).get(scope, {})
            result = config_store.get(RESULTS_KEY, {}).get(scope)
            return {
                'scanning': scope in self._running,
                'error': self._errors.get(scope),
                'progress': self._progress.get(scope),
                'result': visible_results(result, exclusions),
                'exclusions': _exclusion_details(result, exclusions.values()),
            }

    def set_exclusion(self, scope, tmdb_id, season, episode, exclude):
        key = exclusion_key(tmdb_id, season, episode)
        with self._lock:
            all_exclusions = config_store.get(EXCLUSIONS_KEY, {})
            exclusions = all_exclusions.setdefault(scope, {})
            if exclude:
                result = config_store.get(RESULTS_KEY, {}).get(scope, {})
                for show in result.get('shows', []):
                    if show['tmdbId'] != tmdb_id:
                        continue
                    if season is None or any(
                        entry['number'] == season and
                        any(not ep.get('owned') and (episode is None or ep['number'] == episode)
                            for ep in entry['episodes'])
                        for entry in show['seasons']
                    ):
                        exclusions[key] = {'tmdbId': tmdb_id, 'name': show['name'],
                                           'season': season, 'episode': episode}
                        break
                else:
                    raise CompletenessError('That show, season, or episode is no longer in the scan results.')
            else:
                exclusions.pop(key, None)
            config_store.put(EXCLUSIONS_KEY, all_exclusions)
        return self.status(scope)

    def _run(self, source, scope, media, active, libraries):
        try:
            result = self._scan(scope, media, active, libraries)
            current = media.get_active_server()
            if not current or server_scope(source, current, media) != scope:
                raise CompletenessError('The active media server changed during the scan.')
            with self._lock:
                results = config_store.get(RESULTS_KEY, {})
                results[scope] = result
                config_store.put(RESULTS_KEY, results)
                exclusions = config_store.get(EXCLUSIONS_KEY, {}).get(scope, {})
                return visible_results(result, exclusions), None
        except Exception as error:
            # HTTP exception messages can include upstream URLs with credentials.
            message = str(error) if isinstance(error, CompletenessError) else 'Could not finish the episode scan. Check the media server and TMDB connections.'
            logger.warning('TV completeness scan failed (%s)', type(error).__name__)
            with self._lock:
                self._errors[scope] = message
            return None, message
        finally:
            with self._lock:
                self._running.discard(scope)

    def _scan(self, scope, media, active, libraries):
        inventory = {}
        unchecked = set()
        resolved = {}
        for library in libraries:
            shows, error = media.get_shows(library, fresh=True)
            if error:
                raise CompletenessError(f'Could not load shows in "{library}".')
            episodes, error = media.get_library_episodes(library)
            if error:
                raise CompletenessError(f'Could not load episodes in "{library}".')
            for show in shows:
                tmdb_id = show.get('tmdbId')
                imdb_id = show.get('imdbId')
                if not tmdb_id and imdb_id:
                    if imdb_id not in resolved:
                        resolved[imdb_id], _ = self._tmdb.resolve_tv_tmdb_id(imdb_id=imdb_id)
                    tmdb_id = resolved[imdb_id]
                show_id = show.get('serverId')
                owned = episodes.get(show_id, set())
                if not tmdb_id or not show_id or owned is None:
                    unchecked.add(tmdb_id or show_id or (library, show['name'], show.get('year')))
                    continue
                records = inventory.setdefault(tmdb_id, {})
                record = records.setdefault(library, {
                    'name': show['name'], 'year': show.get('year'), 'owned': set(),
                })
                record['owned'].update(owned)

        today = date.today()
        unchecked_details = []
        with self._lock:
            self._progress[scope] = {'processed': 0, 'total': len(inventory), 'currentShow': ''}
        with ThreadPoolExecutor(max_workers=5) as pool:
            catalog = pool.map(lambda tmdb_id: self._aired_catalog(tmdb_id, today), inventory)
            missing = []
            checked = 0
            for processed, ((tmdb_id, records), (metadata, failure, season)) in enumerate(
                zip(inventory.items(), catalog), 1,
            ):
                name = next(iter(records.values()))['name']
                with self._lock:
                    self._progress[scope] = {
                        'processed': processed,
                        'total': len(inventory),
                        'currentShow': name,
                    }
                if metadata is None:
                    unchecked.add(tmdb_id)
                    detail = f'{name} (TMDB {tmdb_id}) · {", ".join(records)}'
                    if season is not None:
                        detail += f' · Season {season}'
                    detail = redact_sensitive_text(f'{detail} · {failure}')
                    unchecked_details.append(detail)
                    continue
                checked += 1
                seasons = metadata['seasons']
                for library, record in records.items():
                    episode_seasons = self._episode_seasons(seasons, record['owned'])
                    if any(not episode['owned'] for season in episode_seasons for episode in season['episodes']):
                        missing.append({'tmdbId': tmdb_id, 'name': metadata['name'] or record['name'], 'year': record['year'],
                                        'posterUrl': metadata['posterUrl'], 'library': library,
                                        'seasons': episode_seasons})
        if media.get_active_server() is not active:
            raise CompletenessError('The media server connection changed during the scan. Run it again.')
        if not checked and unchecked:
            count = len(unchecked)
            label = 'show' if count == 1 else 'shows'
            message = f'The episode scan could not verify any shows. {count} {label} could not be checked.'
            if unchecked_details:
                message += ' ' + '; '.join(unchecked_details[:5])
                if len(unchecked_details) > 5:
                    message += f' (+{len(unchecked_details) - 5} more)'
            raise CompletenessError(message)
        return {
            'libraries': libraries,
            'checkedCount': checked,
            'uncheckedCount': len(unchecked),
            'uncheckedDetails': unchecked_details,
            'completedAt': datetime.now(timezone.utc).isoformat(),
            'includesOwnedEpisodes': True,
            'shows': sorted(missing, key=lambda show: (show['name'].casefold(), show['library'])),
        }

    def _aired_catalog(self, tmdb_id, today):
        season = None
        try:
            metadata = self._tmdb.get_tv_scan_metadata(tmdb_id)
            if metadata is None:
                return None, TmdbEpisodeMetadataError('HTTP 404', 404), None
            seasons = {}
            for season in metadata['seasons']:
                episodes = self._tmdb.get_tv_season_episodes(tmdb_id, season)
                seasons[season] = list(aired_episodes(episodes, today))
        except TmdbEpisodeMetadataError as error:
            if error.status in (401, 403):
                raise CompletenessError(f'TMDB denied the episode scan ({error}). Check the TMDB configuration.') from None
            return None, error, season
        return {**metadata, 'seasons': seasons}, None, None

    @staticmethod
    def _episode_seasons(seasons, owned):
        owned_seasons = {season for season, _ in owned}
        return [
            {
                'number': season,
                'wholeSeason': season not in owned_seasons,
                'episodes': [
                    {**episode, 'owned': (season, episode['number']) in owned}
                    for episode in episodes
                ],
            }
            for season, episodes in seasons.items() if episodes
        ]
