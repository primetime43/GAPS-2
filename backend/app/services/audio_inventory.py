"""Read owned media and audio stream metadata through media server APIs."""
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import requests
from plexapi.exceptions import PlexApiException
from requests.exceptions import RequestException

from app.services import audio_store, config_store, movie_store
from app.services.poster_urls import poster_url

AUDIO_ITEM_LIMIT = None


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


def plex_pages(server, section, libtype, check, *, item_limit=AUDIO_ITEM_LIMIT):
    # PlexAPI 4.18 search() uses fetchItems(), which concatenates pages and
    # advances by the requested count even if the server returned fewer items.
    key = section._buildSearchKey(libtype=libtype)
    start = 0
    total = None
    batch = audio_store.BATCH_SIZE
    guard = movie_store.PageGuard()
    while True:
        check()
        data = server.query(key, headers={'X-Plex-Container-Start': str(start),
                                          'X-Plex-Container-Size': str(batch)})
        check()
        try:
            if data is None or data.tag != 'MediaContainer' or len(data) > batch:
                raise ValueError
            if int(data.get('offset', start)) != start or int(data.get('size', len(data))) != len(data):
                raise ValueError
            if data.get('totalSize') is not None:
                reported = int(data.get('totalSize'))
                if total is not None and total != reported:
                    raise ValueError
                total = reported
            start += len(data)
            if total is not None and (start > total or (not len(data) and start < total)):
                raise ValueError
            items = section.findItems(data, initpath=key)
            if len(items) != len(data) or any(item.ratingKey is None for item in items):
                raise ValueError
            guard.check(item.ratingKey for item in items)
        except (TypeError, ValueError, AttributeError) as error:
            raise AudioInventoryError('Invalid Plex inventory page.') from error
        if item_limit is not None and start > item_limit:
            raise AudioInventoryError('The library exceeds the audio scan item limit.')
        yield items, total
        if start == total or (total is None and not items):
            return


def plex_items(service, library, kind, *, report_total=lambda _: None, check=lambda: None):
    active = service.get_active_server()
    server = service._get_server(active['server'])
    if server is None:
        raise AudioInventoryError('Plex server is unavailable.')
    section = server.library.section(library)
    base = active.get('serverUrl') or server._baseurl
    with audio_store.library_index() as index:
        if kind == 'tv':
            for shows, _ in plex_pages(server, section, 'show', check):
                years = []
                for show in shows:
                    check()
                    years.append((str(show.ratingKey), getattr(show, 'year', None)))
                index.add(years)
        artwork = False
        libtype = 'movie' if kind == 'movie' else 'episode'
        for page, total in plex_pages(server, section, libtype, check):
            report_total(total)
            if not page:
                continue
            if kind == 'movie' and not artwork:
                try:
                    for groups, _ in plex_pages(server, section, 'collection', check):
                        covers = []
                        for group in groups:
                            check()
                            if group.thumb:
                                covers.append((group.title.casefold(),
                                               poster_url('plex', base, server._token, thumb=group.thumb)))
                        index.add(covers)
                except (PlexApiException, RequestException, AudioInventoryError):
                    # Optional artwork must never expose an incomplete lookup.
                    index.clear()
                artwork = True
            if kind == 'movie':
                names = []
                for item in page:
                    check()
                    names.extend(tag.tag.casefold() for tag in item.collections if tag.tag)
                posters = index.page(names)
                years = {}
            else:
                posters = {}
                years = index.page(getattr(item, 'grandparentRatingKey', None) for item in page)
            yield from _plex_rows(page, library, kind, base, server, years, posters, check)


def _plex_rows(items, library, kind, base, server, shows, collection_posters, check):
    machine_id = getattr(server, 'machineIdentifier', None)
    for item in items:
        check()
        series_id = getattr(item, 'grandparentRatingKey', None)
        thumb = (getattr(item, 'grandparentThumb', None) or item.thumb) if series_id else item.thumb
        collections = []
        if kind == 'movie':
            collections = [{'id': tag.tag.casefold(), 'name': tag.tag}
                           for tag in item.collections if tag.tag]
            for collection in collections:
                if collection['id'] in collection_posters:
                    collection['posterUrl'] = collection_posters[collection['id']]
        check()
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
            'year': shows.get(str(series_id)) if kind == 'tv' else getattr(item, 'year', None),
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

    def __init__(self, source, service):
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
        self.collection_warning = False

    @staticmethod
    def _params(kind, **params):
        return {
            'IncludeItemTypes': kind, 'Recursive': 'true', 'ExcludeLocationTypes': 'Virtual',
            'EnableUserData': 'false', 'CollapseBoxSetItems': 'false', **params,
        }

    @staticmethod
    def _owned(items):
        return [item for item in items if item.get('Id') and item.get('LocationType') != 'Virtual'
                and not item.get('IsVirtualItem') and not item.get('IsPlaceHolder')]

    def _pages(self, kind, batch, check, **params):
        headers = self.service.connection_headers(self.connection.api_key)
        query = self._params(kind, Limit=str(batch), **params)
        start = 0
        total = None
        guard = movie_store.PageGuard()
        while True:
            check()
            try:
                response = requests.get(self.connection.items_url, headers=headers,
                                        params={**query, 'StartIndex': str(start)},
                                        timeout=self.timeout, allow_redirects=False)
                if response.status_code != 200:
                    raise AudioInventoryError(f'Media server {kind} request failed (HTTP {response.status_code}).')
                data = response.json()
                page = data['Items']
                reported = data.get('TotalRecordCount')
                if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
                    raise ValueError
                if reported is not None:
                    if type(reported) is not int or (total is not None and total != reported):
                        raise ValueError
                    total = reported
                start += len(page)
                if len(page) > batch or (AUDIO_ITEM_LIMIT is not None and start > AUDIO_ITEM_LIMIT):
                    raise ValueError
                guard.check(item.get('Id') or item for item in page)
                if total is not None and (start > total or (not page and start < total)):
                    raise ValueError
            except (RequestException, KeyError, TypeError, ValueError) as error:
                raise AudioInventoryError(f'Could not read the {kind} inventory.') from error
            check()
            yield self._owned(page), total
            if start == total or (total is None and len(page) < batch):
                return

    def movie_pages(self, library, batch, check):
        library_id = self.libraries.get(library)
        if not library_id:
            raise AudioInventoryError('Selected library is unavailable.')
        for items, total in self._pages('Movie', batch, check, ParentId=library_id,
                                        Fields='MediaSources,MediaStreams'):
            yield self._rows(items, library, {}), total

    def _collection(self, box):
        collection = {'id': box['Id'], 'name': box.get('Name') or ''}
        tag = (box.get('ImageTags') or {}).get('Primary')
        if tag:
            collection['posterUrl'] = poster_url(self.source, self.base, self.connection.api_key,
                                                 item_id=box['Id'], image_tag=tag)
        return collection

    def store_collections(self, snapshot, batch, check):
        if not snapshot.count:
            return
        position = 0
        try:
            for boxes, _ in self._pages('BoxSet', batch, check):
                snapshot.add_groups(position, [self._collection(box) for box in boxes])
                position += len(boxes)
        except AudioInventoryError:
            self.collection_warning = True
            return
        # Buffer identifiers only. No SQLite transaction spans a server call.
        links, completed = [], []

        def flush():
            snapshot.write_collections(links, completed)
            links.clear()
            completed.clear()

        for index, group_id in snapshot.groups():
            try:
                for movies, _ in self._pages('Movie', batch, check, ParentId=group_id):
                    for movie in movies:
                        if len(links) == batch:
                            flush()
                        links.append((movie['Id'], index))
            except AudioInventoryError:
                self.collection_warning = True
                continue
            completed.append(index)
            if len(completed) == 64:
                flush()
        flush()

    def episode_pages(self, library, batch, check):
        library_id = self.libraries.get(library)
        if not library_id:
            raise AudioInventoryError('Selected library is unavailable.')
        with audio_store.library_index() as index:
            for shows, _ in self._pages('Series', batch, check, ParentId=library_id):
                index.add((show['Id'], {key: show.get(key) for key in
                                       ('Id', 'ProductionYear', 'ImageTags', 'ServerId')}) for show in shows)
            for items, total in self._pages('Episode', batch, check, ParentId=library_id,
                                            Fields='MediaSources,MediaStreams'):
                parents = index.page(item.get('SeriesId') for item in items)
                yield self._rows(items, library, parents), total

    def _rows(self, items, library, shows):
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

