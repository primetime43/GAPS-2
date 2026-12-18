"""Read owned media and audio stream metadata through media server APIs."""
from collections import defaultdict
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from plexapi.exceptions import PlexApiException
from requests.exceptions import RequestException

from app.services import config_store
from app.services.poster_urls import poster_url

AUDIO_ITEM_LIMIT = 100_000

class AudioInventoryError(Exception):
    pass


def plex_web_url(machine_id, item_id):
    if not machine_id or not item_id:
        return None
    query = urlencode({'key': f'/library/metadata/{item_id}'})
    return f'https://app.plex.tv/desktop/#!/server/{quote(str(machine_id), safe="")}/details?{query}'


def item_web_url(source, base, server_id, item_id):
    if not item_id:
        return None
    url = urlsplit(base)
    if url.scheme not in ('http', 'https') or not url.hostname:
        return None
    web_base = urlunsplit((url.scheme, url.netloc.rsplit('@', 1)[-1], url.path.rstrip('/'), '', ''))
    params = {'id': item_id}
    if server_id:
        params['serverId'] = server_id
    route = '!/item' if source == 'emby' else '/details'
    return f'{web_base}/web/index.html#{route}?{urlencode(params)}'


def plex_items(service, library, kind, *, report_total=lambda _: None):
    active = service.get_active_server()
    server = service._get_server(active['server'])
    if server is None:
        raise AudioInventoryError('Plex server is unavailable.')
    section = server.library.section(library)
    base = active.get('serverUrl') or server._baseurl
    machine_id = getattr(server, 'machineIdentifier', None)
    shows = {} if kind == 'movie' else {
        str(show.ratingKey): show for show in section.search(libtype='show', maxresults=AUDIO_ITEM_LIMIT)
    }
    items = section.search(libtype='movie' if kind == 'movie' else 'episode', maxresults=AUDIO_ITEM_LIMIT + 1)
    if len(items) > AUDIO_ITEM_LIMIT:
        raise AudioInventoryError('The library exceeds the audio scan item limit.')
    report_total(len(items))
    collection_posters = {}
    if kind == 'movie' and items:
        try:
            collection_posters = {collection.title.casefold(): poster_url('plex', base, server._token, thumb=collection.thumb)
                                  for collection in section.collections() if collection.thumb}
        except (PlexApiException, RequestException):
            # Audio analysis can continue if optional collection artwork is unavailable.
            pass
    for item in items:
        series_id = getattr(item, 'grandparentRatingKey', None)
        show = shows.get(str(series_id))
        thumb = (getattr(item, 'grandparentThumb', None) or item.thumb) if series_id else item.thumb
        collections = []
        if kind == 'movie':
            collections = [{'id': tag.tag.casefold(), 'name': tag.tag}
                           for tag in item.collections if tag.tag]
            for collection in collections:
                if collection['id'] in collection_posters:
                    collection['posterUrl'] = collection_posters[collection['id']]
        try:
            if item.isPartialObject():
                item.reload()
            versions = [
                {'height': media.height, 'streams': [stream.languageCode or stream.language
                 for part in media.parts for stream in part.audioStreams()]}
                for media in item.media
            ]
        except Exception:
            # Metadata can disappear if a file is removed while Plex lists it.
            versions = []
        yield {
            'id': str(item.ratingKey), 'title': item.title, 'library': library,
            'year': getattr(show if kind == 'tv' else item, 'year', None),
            'posterUrl': poster_url('plex', base, server._token, thumb=thumb) if thumb else None,
            'webUrl': plex_web_url(machine_id, item.ratingKey),
            'seriesId': str(series_id) if series_id else None,
            'seriesTitle': getattr(item, 'grandparentTitle', None),
            'seriesWebUrl': plex_web_url(machine_id, series_id),
            'seasonWebUrl': plex_web_url(machine_id, getattr(item, 'parentRatingKey', None)),
            'season': getattr(item, 'parentIndex', None), 'episode': getattr(item, 'index', None),
            'collections': collections, 'versions': versions,
        }


class ItemAudioInventory:
    """Shared Emby/Jellyfin inventory. Each movie can belong to several box sets."""

    def __init__(self, source, service, include_collections):
        self.source = source
        self.service = service
        self.connection = service.connection_snapshot()
        if not self.connection:
            raise AudioInventoryError('Connect a media server first.')
        self.base = self.connection.base_url
        self.timeout = config_store.get('preferences', {}).get('mediaServerTimeout', 30)
        libraries, error = service.fetch_libraries(connection=self.connection)
        if error:
            raise AudioInventoryError('Could not read media server libraries.')
        self.libraries = {library['title']: library.get('id') for library in libraries or []}
        self.include_collections = include_collections
        self.collections = defaultdict(list)
        self.collection_warning = False

    def _items(self, kind, **params):
        items, status = self.service._fetch_all_items(self.connection, {
            'IncludeItemTypes': kind, 'Recursive': 'true', 'ExcludeLocationTypes': 'Virtual',
            'EnableUserData': 'false', 'CollapseBoxSetItems': 'false', **params,
        }, self.timeout, max_items=AUDIO_ITEM_LIMIT)
        if status is not None:
            raise AudioInventoryError(f'Media server {kind} request failed (HTTP {status}).')
        return [item for item in items if item.get('Id') and item.get('LocationType') != 'Virtual'
                and not item.get('IsVirtualItem') and not item.get('IsPlaceHolder')]

    def load_collections(self, movie_ids, *, check_cancelled=lambda: None):
        if not self.include_collections or not movie_ids:
            return
        try:
            boxes = self._items('BoxSet')
        except Exception:
            self.collection_warning = True
            return
        for box in boxes:
            check_cancelled()
            try:
                collection = {'id': box['Id'], 'name': box.get('Name') or ''}
                tag = (box.get('ImageTags') or {}).get('Primary')
                if tag:
                    collection['posterUrl'] = poster_url(self.source, self.base, self.connection.api_key,
                                                         item_id=box['Id'], image_tag=tag)
                for movie in self._items('Movie', ParentId=box['Id']):
                    if movie['Id'] in movie_ids:
                        self.collections[movie['Id']].append(collection)
            except Exception:
                self.collection_warning = True

    def library_items(self, library, kind, *, report_total=lambda _: None):
        library_id = self.libraries.get(library)
        if not library_id:
            raise AudioInventoryError('Selected library is unavailable.')
        items = self._items('Movie' if kind == 'movie' else 'Episode', ParentId=library_id,
                            Fields='MediaSources,MediaStreams')
        report_total(len(items))
        shows = {}
        if kind == 'tv':
            shows = {item['Id']: item for item in self._items('Series', ParentId=library_id)}
        for item in items:
            series_id = item.get('SeriesId')
            parent = shows.get(series_id, item)
            server_id = item.get('ServerId') or parent.get('ServerId')
            poster_id = parent['Id']
            tag = (parent.get('ImageTags') or {}).get('Primary')
            if series_id and not tag:
                poster_id = series_id
                tag = item.get('SeriesPrimaryImageTag')
            sources = item.get('MediaSources') or [item]
            versions = []
            for source in sources:
                streams = source.get('MediaStreams')
                if not streams and (len(sources) == 1 or source.get('Id') == item['Id']):
                    streams = item.get('MediaStreams')
                streams = streams or []
                height = next((stream.get('Height') for stream in streams if stream.get('Type') == 'Video'), None)
                versions.append({'height': height, 'streams': [stream.get('Language') for stream in streams
                                 if stream.get('Type') == 'Audio']})
            yield {
                'id': item['Id'], 'title': item.get('Name') or '', 'library': library,
                'seriesId': series_id, 'seriesTitle': item.get('SeriesName'),
                'webUrl': item_web_url(self.source, self.base, server_id, item['Id']),
                'seriesWebUrl': item_web_url(self.source, self.base, server_id, series_id),
                'seasonWebUrl': item_web_url(self.source, self.base, server_id, item.get('SeasonId')),
                'year': parent.get('ProductionYear') if not series_id or series_id in shows else None,
                'season': item.get('ParentIndexNumber'), 'episode': item.get('IndexNumber'),
                'posterUrl': poster_url(self.source, self.base, self.connection.api_key, item_id=poster_id,
                                        image_tag=tag) if tag else None,
                'versions': versions,
                'collections': [],
            }

