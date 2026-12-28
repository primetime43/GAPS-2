import logging
import threading
from urllib.parse import quote
import requests
from app.models.media_connection import ItemServerConnection
from app.services import config_store, movie_store, tv_store
from app.services.poster_urls import poster_url

logger = logging.getLogger(__name__)


class JellyfinService:
    """Jellyfin media server integration."""

    def __init__(self):
        self._server_url: str | None = None
        self._api_key: str | None = None
        self._user_id: str | None = None
        self._active_server: dict | None = None
        self._connection_lock = threading.RLock()
        self._preview: ItemServerConnection | None = None
        self._movies_cache: dict[str, dict] = {}
        self._shows_cache: dict[str, dict] = {}
        # Cached library list. get_movies/get_shows resolve a library name -> id
        # on every call; the list rarely changes, so cache it until the
        # connection changes (None = not loaded yet).
        self._libraries_cache: list | None = None

        # Restore persisted state
        saved = config_store.get('jellyfin', {})
        if saved.get('server_url'):
            self._server_url = saved['server_url']
            self._api_key = saved.get('api_key')
            self._user_id = saved.get('user_id')
            self._active_server = saved.get('active_server')

    def connection_headers(self, api_key: str) -> dict:
        # Jellyfin 12 disables legacy X-Emby-Token authentication. The standard
        # MediaBrowser scheme also works on older servers and with API keys.
        return {'Authorization': f'MediaBrowser Token="{quote(api_key, safe="")}"'}

    def connection_snapshot(self) -> ItemServerConnection | None:
        with self._connection_lock:
            if not self._server_url or not self._api_key:
                return None
            return ItemServerConnection(self._server_url.rstrip('/'), self._api_key, self._user_id)

    # -- Connection --

    def test_connection(self, server_url: str, api_key: str) -> tuple[bool, str | None]:
        """Test connection to a Jellyfin server."""
        try:
            url = f"{server_url.rstrip('/')}/System/Info"
            resp = requests.get(url, headers=self.connection_headers(api_key), timeout=10, allow_redirects=False)
            if resp.status_code == 200:
                info = resp.json()
                return True, info.get('ServerName', 'Jellyfin Server')
            return False, None
        except Exception as e:
            logger.warning("Jellyfin connection test failed for %s: %s", server_url, e)
            return False, None

    def preview_connection(self, server_url: str, api_key: str) -> tuple[str | None, list | None, str | None]:
        server_url = server_url.rstrip('/')
        ok, server_name = self.test_connection(server_url, api_key)
        if not ok:
            return None, None, 'Could not connect to Jellyfin server'

        user_id = None
        try:
            response = requests.get(f'{server_url}/Users', headers=self.connection_headers(api_key), timeout=10, allow_redirects=False)
            if response.status_code == 200:
                users = response.json()
                if users:
                    user_id = users[0]['Id']
        except (requests.RequestException, ValueError, KeyError, TypeError):
            logger.warning('Could not discover the Jellyfin user ID.')

        connection = ItemServerConnection(server_url, api_key, user_id)
        libraries, error = self._read_libraries(connection)
        if error:
            return server_name, None, error
        with self._connection_lock:
            self._preview = connection
        return server_name, libraries, None

    # -- Libraries --

    def clear_libraries_cache(self) -> None:
        with self._connection_lock:
            self._libraries_cache = None

    def fetch_libraries(self, force: bool = False, *, connection: ItemServerConnection | None = None) -> tuple[list | None, str | None]:
        with self._connection_lock:
            current = self.connection_snapshot()
            if not current:
                return None, 'Not connected'
            if connection is not None and connection != current:
                return None, 'Media connection changed.'
            if not force and self._libraries_cache is not None:
                return self._libraries_cache, None

        libraries, error = self._read_libraries(current)
        if error:
            return None, error
        with self._connection_lock:
            if self.connection_snapshot() != current:
                return None, 'Media connection changed.'
            self._libraries_cache = libraries
        return libraries, None

    def _read_libraries(self, connection: ItemServerConnection) -> tuple[list | None, str | None]:
        try:
            if connection.user_id:
                url = f"{connection.base_url}/Users/{connection.user_id}/Views"
            else:
                url = f"{connection.base_url}/Library/VirtualFolders"
            resp = requests.get(url, headers=self.connection_headers(connection.api_key), timeout=10, allow_redirects=False)
            if resp.status_code != 200:
                return None, f'Failed to fetch libraries (HTTP {resp.status_code})'

            data = resp.json()
            items = data.get('Items', data) if isinstance(data, dict) else data

            libraries = []
            for item in items:
                coll_type = item.get('CollectionType', item.get('collectionType', ''))
                lib_type = 'movie' if coll_type == 'movies' else coll_type or 'unknown'
                libraries.append({
                    'title': item.get('Name', item.get('name', '')),
                    'type': lib_type,
                    'id': item.get('Id', item.get('ItemId', '')),
                })

            return libraries, None
        except Exception as e:
            return None, str(e)

    def test_active_connection(self) -> tuple[bool, str | None]:
        connection = self.connection_snapshot()
        if not connection:
            return False, 'Not connected'
        return self.test_connection(connection.base_url, connection.api_key)

    def refresh_connection(self) -> tuple[bool, str | None, list | None]:
        connection = self.connection_snapshot()
        if not connection:
            return False, 'Not connected', None
        ok, _ = self.test_connection(connection.base_url, connection.api_key)
        if not ok:
            return False, 'Could not reach server', None
        self.clear_movies_cache()
        self.clear_shows_cache()
        libs, error = self.fetch_libraries(force=True, connection=connection)
        if error:
            return False, error, None
        with self._connection_lock:
            if self.connection_snapshot() != connection:
                return False, 'Media connection changed.', None
            if self._active_server:
                active = {**self._active_server, 'libraries': libs}
                self._persist_connection(connection, active)
                self._active_server = active
        return True, None, libs

    # -- Active Server --

    def _persist_connection(self, connection: ItemServerConnection, active: dict) -> None:
        config_store.put('jellyfin', {
            'server_url': connection.base_url,
            'api_key': connection.api_key,
            'user_id': connection.user_id,
            'active_server': active,
        })

    def save_active_server(self, server_url: str, api_key: str, server_name: str, libraries: list | None = None) -> None:
        server_url = server_url.rstrip('/')
        with self._connection_lock:
            connection = ItemServerConnection(server_url, api_key)
            for known in (self._preview, self.connection_snapshot()):
                if known and (known.base_url, known.api_key) == (server_url, api_key):
                    connection = known
                    break
            active = {
                'server': server_name,
                'server_url': server_url,
                'libraries': libraries if isinstance(libraries, list) else [],
            }
            self._persist_connection(connection, active)
            self._server_url, self._api_key, self._user_id = connection.base_url, connection.api_key, connection.user_id
            self._active_server = active
            self._preview = None
            self.clear_movies_cache()
            self.clear_shows_cache()
            self.clear_libraries_cache()

    def get_active_server(self) -> dict | None:
        with self._connection_lock:
            return self._active_server

    def remove_active_server(self) -> None:
        with self._connection_lock:
            config_store.remove('jellyfin')
            self._active_server = None
            self._server_url = None
            self._api_key = None
            self._user_id = None
            self._preview = None
            self.clear_movies_cache()
            self.clear_shows_cache()
            self.clear_libraries_cache()

    # -- Movies --

    def clear_movies_cache(self) -> None:
        with self._connection_lock:
            self._movies_cache = {}

    def _fetch_all_items(self, connection: ItemServerConnection, base_params: dict, timeout, *, max_items=None, page_sink=None) -> tuple[list | None, int | None]:
        """Fetch every item across pages. A single /Items response is capped, so a
        library larger than the cap would otherwise be silently truncated; page via
        StartIndex until TotalRecordCount is reached. Returns (items, None) on
        success or (None, http_status) on a non-200. Network errors propagate to
        the caller's try/except.
        """
        page_size = 10000 if max_items is None else min(1000, max_items + 1)
        pages_left = 1000  # Legacy callers accumulating a list only.
        if page_sink:
            kind = base_params.get('IncludeItemTypes')
            batch = 2000 if kind == 'Episode' else movie_store.BATCH
            guard = None
            page_size = batch
        reported = None
        items: list = []
        start = 0
        headers = self.connection_headers(connection.api_key)
        while page_sink or pages_left:
            pages_left -= 1
            params = {**base_params, 'StartIndex': str(start), 'Limit': str(page_size)}
            resp = requests.get(connection.items_url, headers=headers, params=params, timeout=timeout, allow_redirects=False)
            if resp.status_code != 200:
                return None, resp.status_code
            data = resp.json()
            page = data.get('Items', []) or []
            if max_items is not None and start + len(page) > max_items:
                raise ValueError('Media inventory exceeds the item limit.')
            if page_sink:
                total = data.get('TotalRecordCount')
                if not isinstance(data.get('Items'), list) or len(page) > page_size:
                    raise ValueError('Invalid movie page.')
                if total is not None:
                    if type(total) is not int or (reported is not None and reported != total):
                        raise ValueError('Movie inventory changed during scan.')
                    reported = total
                if reported is not None and (start + len(page) > reported or (not page and start < reported)):
                    raise ValueError('Incomplete movie inventory.')
                if reported is None:
                    # A finite total already bounds the loop. Without one a
                    # server ignoring StartIndex could repeat pages forever.
                    guard = guard or movie_store.PageGuard()
                    guard.check(item.get('Id') or item for item in page)
                page_sink(page)
            else:
                items.extend(page)
            if not page:
                break
            start += len(page)
            total = reported if page_sink else data.get('TotalRecordCount')
            if isinstance(total, int):
                # TotalRecordCount is authoritative — keep paging even if the
                # server returned a short page (some configs cap below our Limit).
                if start >= total:
                    break
            elif len(page) < page_size and not (page_sink and kind == 'Episode'):
                break
        return items, None

    def get_movies(self, library_name: str) -> tuple[list[dict] | None, str | None]:
        inventory, error = self.get_movie_inventory(library_name)
        return (list(inventory['movies']) if inventory is not None else None), error

    def get_movie_inventory(self, library_name: str, *, refresh: bool = False) -> tuple[dict | None, str | None]:
        with self._connection_lock:
            connection = self.connection_snapshot()
            cached = self._movies_cache.get(library_name)
        if cached is not None and not refresh:
            return cached, None

        if not connection:
            return None, 'Not connected'

        # Find the library ID by name
        libs, err = self.fetch_libraries(connection=connection)
        if err:
            return None, err

        library_id = None
        for lib in (libs or []):
            if lib['title'] == library_name:
                library_id = lib.get('id')
                break

        if not library_id:
            return None, f'Library "{library_name}" not found'

        try:
            base_params = {
                'IncludeItemTypes': 'Movie',
                'Fields': 'ProviderIds,Overview',
                'Recursive': 'true',
            }
            if library_id:
                base_params['ParentId'] = library_id

            prefs = config_store.get('preferences', {})
            timeout = prefs.get('mediaServerTimeout', 30)
            builder = movie_store.Inventory()

            def convert(item):
                provider_ids = item.get('ProviderIds', {})
                imdb_id = provider_ids.get('Imdb')
                tmdb_id = None
                tvdb_id = provider_ids.get('Tvdb')

                tmdb_str = provider_ids.get('Tmdb')
                if tmdb_str:
                    try:
                        tmdb_id = int(tmdb_str)
                    except ValueError:
                        pass

                image_url = None
                if item.get('ImageTags', {}).get('Primary'):
                    image_url = poster_url('jellyfin', connection.base_url, connection.api_key,
                                           item_id=item['Id'], image_tag=item['ImageTags']['Primary'])

                year = item.get('ProductionYear')

                return {
                    'name': item.get('Name', ''),
                    'year': year,
                    'overview': item.get('Overview', ''),
                    'posterUrl': image_url,
                    'imdbId': imdb_id,
                    'tmdbId': tmdb_id,
                    'tvdbId': tvdb_id,
                }

            def consume(page):
                builder.add(page, lambda item: item.get('Id'), convert)

            _, status = self._fetch_all_items(connection, base_params, timeout, page_sink=consume)
            if status is not None:
                return None, f'Failed to fetch movies (HTTP {status})'

            with self._connection_lock:
                if self.connection_snapshot() != connection:
                    return None, "Media connection changed."
                inventory = builder.result()
                self._movies_cache[library_name] = inventory

            return inventory, None

        except Exception as e:
            return None, str(e)

    @property
    def movies_cache(self) -> dict:
        with self._connection_lock:
            return dict(self._movies_cache)

    # -- TV Shows --

    def clear_shows_cache(self) -> None:
        with self._connection_lock:
            self._shows_cache = {}

    def get_shows(self, library_name: str, *, fresh: bool = False) -> tuple[list[dict] | None, str | None]:
        """Fetch TV shows (with TheTVDB IDs) from a library, cached per library."""
        inventory, error = self.get_show_inventory(library_name, refresh=fresh, cache_result=not fresh)
        return (list(inventory['shows']) if inventory is not None else None), error

    def get_show_inventory(self, library_name: str, *, refresh: bool = False,
                           cache_result: bool = True) -> tuple[dict | None, str | None]:
        with self._connection_lock:
            connection = self.connection_snapshot()
            cached = self._shows_cache.get(library_name)
        if cached is not None and not refresh:
            return cached, None

        if not connection:
            return None, 'Not connected'

        libs, err = self.fetch_libraries(connection=connection)
        if err:
            return None, err

        library_id = None
        for lib in (libs or []):
            if lib['title'] == library_name:
                library_id = lib.get('id')
                break

        if not library_id:
            return None, f'Library "{library_name}" not found'

        try:
            base_params = {
                'IncludeItemTypes': 'Series',
                'Fields': 'ProviderIds,Overview',
                'Recursive': 'true',
            }
            if library_id:
                base_params['ParentId'] = library_id

            prefs = config_store.get('preferences', {})
            timeout = prefs.get('mediaServerTimeout', 30)
            builder = tv_store.Inventory()

            def convert(item):
                provider_ids = item.get('ProviderIds', {})
                imdb_id = provider_ids.get('Imdb')
                tmdb_id = None
                tvdb_id = None

                tmdb_str = provider_ids.get('Tmdb')
                if tmdb_str:
                    try:
                        tmdb_id = int(tmdb_str)
                    except ValueError:
                        pass

                tvdb_str = provider_ids.get('Tvdb')
                if tvdb_str:
                    try:
                        tvdb_id = int(tvdb_str)
                    except ValueError:
                        pass

                image_url = None
                if item.get('ImageTags', {}).get('Primary'):
                    image_url = poster_url('jellyfin', connection.base_url, connection.api_key,
                                           item_id=item['Id'], image_tag=item['ImageTags']['Primary'])

                return {
                    'serverId': item.get('Id'),
                    'name': item.get('Name', ''),
                    'year': item.get('ProductionYear'),
                    'overview': item.get('Overview', ''),
                    'posterUrl': image_url,
                    'imdbId': imdb_id,
                    'tmdbId': tmdb_id,
                    'tvdbId': tvdb_id,
                }

            def consume(page):
                builder.add(map(convert, page))

            _, status = self._fetch_all_items(connection, base_params, timeout, page_sink=consume)
            if status is not None:
                return None, f'Failed to fetch shows (HTTP {status})'
            inventory = builder.result()
            with self._connection_lock:
                if self.connection_snapshot() != connection:
                    return None, "Media connection changed."
                if cache_result:
                    self._shows_cache[library_name] = inventory

            return inventory, None

        except Exception as e:
            return None, str(e)


    def get_library_episodes(self, library_name: str, *, sink=None):
        from app.services.media_servers import load_item_episodes

        connection = self.connection_snapshot()
        if not connection:
            return None, 'Not connected'
        timeout = config_store.get('preferences', {}).get('mediaServerTimeout', 30)
        return load_item_episodes(self, library_name, connection, timeout, sink=sink)

    @property
    def shows_cache(self) -> dict:
        with self._connection_lock:
            return dict(self._shows_cache)
