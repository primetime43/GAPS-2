"""Read owned media and audio stream metadata through media server APIs."""
from collections import defaultdict

from app.services import config_store
from app.services.poster_urls import poster_url


class AudioInventoryError(Exception):
    pass


def plex_items(service, library, kind, *, report_total=lambda _: None):
    active = service.get_active_server()
    server = service._get_server(active['server'])
    if server is None:
        raise AudioInventoryError('Plex server is unavailable.')
    section = server.library.section(library)
    shows = {} if kind == 'movie' else {str(show.ratingKey): show for show in section.search(libtype='show')}
    items = section.search(libtype='movie' if kind == 'movie' else 'episode')
    report_total(len(items))
    for item in items:
        series_id = getattr(item, 'grandparentRatingKey', None)
        show = shows.get(str(series_id))
        thumb = (getattr(item, 'grandparentThumb', None) or item.thumb) if series_id else item.thumb
        collections = []
        if kind == 'movie':
            collections = [{'id': tag.tag.casefold(), 'name': tag.tag}
                           for tag in item.collections if tag.tag]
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
            'posterUrl': poster_url('plex', active.get('serverUrl') or server._baseurl, server._token,
                                    thumb=thumb) if thumb else None,
            'seriesId': str(series_id) if series_id else None,
            'seriesTitle': getattr(item, 'grandparentTitle', None),
            'season': getattr(item, 'parentIndex', None), 'episode': getattr(item, 'index', None),
            'collections': collections, 'versions': versions,
        }


class ItemAudioInventory:
    """Shared Emby/Jellyfin inventory. Each movie can belong to several box sets."""

    def __init__(self, source, service, include_collections):
        self.source = source
        self.service = service
        self.base = service._base()
        self.url = f'{self.base}/Users/{service._user_id}/Items' if service._user_id else f'{self.base}/Items'
        self.timeout = config_store.get('preferences', {}).get('mediaServerTimeout', 30)
        libraries, error = service.fetch_libraries()
        if error:
            raise AudioInventoryError('Could not read media server libraries.')
        self.libraries = {library['title']: library.get('id') for library in libraries or []}
        self.include_collections = include_collections
        self.collections = defaultdict(list)
        self.collection_warning = False

    def _items(self, kind, **params):
        items, status = self.service._fetch_all_items(self.url, {
            'IncludeItemTypes': kind, 'Recursive': 'true', 'ExcludeLocationTypes': 'Virtual',
            'EnableUserData': 'false', 'CollapseBoxSetItems': 'false', **params,
        }, self.timeout)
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
                for movie in self._items('Movie', ParentId=box['Id']):
                    if movie['Id'] in movie_ids:
                        self.collections[movie['Id']].append({'id': box['Id'], 'name': box.get('Name') or ''})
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
                'year': parent.get('ProductionYear') if not series_id or series_id in shows else None,
                'season': item.get('ParentIndexNumber'), 'episode': item.get('IndexNumber'),
                'posterUrl': poster_url(self.source, self.base, self.service._api_key, item_id=poster_id,
                                        image_tag=tag) if tag else None,
                'versions': versions,
                'collections': [],
            }

