import logging
import os
import threading

import plexapi
from plexapi.myplex import MyPlexPinLogin, MyPlexAccount
from plexapi.server import PlexServer

from app.services import config_store, movie_store, tv_store
from app.services.audio_inventory import plex_pages
from app.services.build_info import VERSION
from app.services.poster_urls import poster_url

logger = logging.getLogger(__name__)

PLEX_CLIENT_HEADERS = {
    'X-Plex-Product': 'GAPS 2',
    'X-Plex-Device-Name': 'GAPS 2',
    'X-Plex-Version': os.environ.get('APP_VERSION', '').removeprefix('v') or VERSION,
}

# PlexAPI's account and server classes copy this shared header dictionary for
# every request. Updating it once keeps OAuth, discovery, direct connections,
# and reconnects under the same recognizable Plex Authorized Devices entry.
plexapi.BASE_HEADERS.update(PLEX_CLIENT_HEADERS)


class PlexService:

    def __init__(self):
        self._connection_lock = threading.Lock()
        # Network calls publish their results only if no explicit removal occurred.
        self._removal_generation = 0
        self._pin: MyPlexPinLogin | None = None
        self._token: str | None = None
        self._resources: dict = {}          # server_name -> connection info for dropdown
        self._server_conn: PlexServer | None = None
        self._server_conn_name: str | None = None
        self._preview: tuple[str, str, str] | None = None
        self._active_server: dict | None = None
        self._movies_cache: dict[str, dict] = {}
        self._movies_cache_lock = threading.Lock()
        self._shows_cache: dict[str, dict] = {}
        self._shows_cache_lock = threading.Lock()

        # Restore persisted state
        saved = config_store.get('plex', {})
        if saved.get('token'):
            self._token = saved['token']
        if saved.get('active_server'):
            self._active_server = saved['active_server']

    # -- Auth --

    def authenticate(self) -> str:
        with self._connection_lock:
            generation = self._removal_generation
            self._preview = None
        pin = MyPlexPinLogin(oauth=True, headers=PLEX_CLIENT_HEADERS)
        oauth_url = pin.oauthUrl()
        with self._connection_lock:
            if self._removal_generation != generation:
                return ''
            self._pin = pin
        return oauth_url

    def check_login(self) -> bool:
        pin = self._pin
        if pin is None:
            return False
        authenticated = bool(pin.token) or pin.checkLogin()
        return pin is self._pin and authenticated

    # -- Manual connection --

    def _timeout(self) -> int:
        prefs = config_store.get('preferences', {})
        return prefs.get('mediaServerTimeout', 30)

    def connect_manual(self, server_url: str, token: str) -> tuple[bool, str | None, list | None, str | None]:
        """Connect directly to a Plex server using URL and token."""
        with self._connection_lock:
            generation = self._removal_generation
        try:
            server = PlexServer(server_url, token, timeout=self._timeout())
            libraries = [
                {'title': section.title, 'type': section.type}
                for section in server.library.sections()
            ]
            with self._connection_lock:
                if self._removal_generation != generation:
                    return False, None, None, 'Media connection changed.'
                self.clear_movies_cache()
                self.clear_shows_cache()
                self._server_conn = server
                self._server_conn_name = server.friendlyName
                self._token = token
            return True, server.friendlyName, libraries, None
        except Exception:
            return False, None, None, 'Could not connect to the Plex server with these credentials.'

    # -- Servers --

    def fetch_servers(self) -> tuple[list[str], str | None]:
        with self._connection_lock:
            generation = self._removal_generation
            if self._pin and self._pin.token:
                self._token = self._pin.token
            token = self._token
            if not token:
                return [], None

            # Clear stale connection so _get_server uses fresh credentials.
            self._server_conn = None
            self._server_conn_name = None
            self._preview = None

        try:
            account = MyPlexAccount(token=token)
            resources = [r for r in account.resources()
                         if r.owned and r.connections and 'server' in r.provides]
            servers = [r.name for r in resources]
            # Store connection info for the connection URL dropdown
            connections = {}
            for r in resources:
                connections[r.name] = {
                    'connections': [
                        {'uri': c.uri, 'local': c.local}
                        for c in r.connections
                    ],
                }
            with self._connection_lock:
                if self._removal_generation != generation:
                    return [], None
                self._resources = connections
            return servers, token
        except Exception as e:
            logger.warning("Failed to fetch servers via MyPlexAccount: %s", e)
            return [], None

    # -- Server connection (cached) --

    def _get_server(self, server_name: str, *, preview: bool = False) -> PlexServer | None:
        """Get a cached server connection, or connect if needed."""
        with self._connection_lock:
            generation = self._removal_generation
            active = self._active_server
            if active and active['server'] != server_name:
                active = None
            token = (active or {}).get('token', self._token) if not preview else self._token
            cached = self._server_conn
            if cached and self._server_conn_name == server_name and cached._token == token:
                return cached

        server = None
        # Try direct URL from active server (manual connection)
        if active and active.get('serverUrl') and (not preview or active.get('token') == token):
            try:
                server = PlexServer(active['serverUrl'], token, timeout=self._timeout())
            except Exception as e:
                logger.warning("Failed to connect to Plex via stored URL: %s", e)

        # Fall back to MyPlexAccount discovery. plexapi tries all connection URIs
        # in parallel, so a short per-URI timeout caps the total wait — important
        # when running in environments (e.g. Docker) where plex.direct DNS names
        # don't resolve and several URIs are unreachable.
        discovered_url = None
        try:
            if server is None and token:
                account = MyPlexAccount(token=token)
                server = account.resource(server_name).connect(timeout=8)
                discovered_url = getattr(server, '_baseurl', None)
                logger.info("Connected to Plex server '%s' via MyPlexAccount (%s)", server_name, discovered_url)
            if server is None:
                return None
            with self._connection_lock:
                if self._removal_generation != generation:
                    return None
                self._server_conn = server
                self._server_conn_name = server_name
                # Cache the URL that actually worked so future connects skip discovery.
                if (not preview and discovered_url and active and self._active_server is active
                        and active.get('serverUrl') != discovered_url):
                    active['serverUrl'] = discovered_url
                    config_store.put('plex', {
                        'token': token,
                        'active_server': active,
                    })
            return server
        except Exception as e:
            logger.warning("MyPlexAccount connection to '%s' failed: %s", server_name, e)
            return None

    def get_connections(self, server_name: str) -> list[dict]:
        """Return available connection URLs for a server from the cached resources."""
        connections = []
        resource = self._resources.get(server_name)
        if not resource:
            return connections
        seen = set()
        for conn in resource.get('connections', []):
            url = conn.get('uri', '')
            if not url or url in seen:
                continue
            seen.add(url)
            is_local = conn.get('local', False)
            label = f"{'Local' if is_local else 'Remote'}: {url}"
            connections.append({'url': url, 'local': is_local, 'label': label})
        return connections

    # -- Connection testing --

    def test_active_connection(self) -> tuple[bool, str | None]:
        """Test if the active server is reachable."""
        with self._connection_lock:
            if not self._active_server:
                return False, 'No active server'
            server_name = self._active_server['server']
            # Clear cached connection to force a fresh attempt.
            self._server_conn = None
            self._server_conn_name = None
        server = self._get_server(server_name)
        if server is None:
            return False, 'Could not reach server'
        return True, server_name

    def refresh_connection(self) -> tuple[bool, str | None, list | None]:
        """Re-establish connection and refresh libraries."""
        with self._connection_lock:
            active = self._active_server
            if not active:
                return False, 'No active server', None
            # Clear cached connection and inventory.
            self._server_conn = None
            self._server_conn_name = None
            self.clear_movies_cache()
            self.clear_shows_cache()
        server = self._get_server(active['server'])
        if server is None:
            return False, 'Could not reach server', None
        try:
            libraries = [
                {'title': section.title, 'type': section.type}
                for section in server.library.sections()
            ]
            with self._connection_lock:
                if self._active_server is not active:
                    return False, 'Media connection changed.', None
                active['libraries'] = libraries
                config_store.put('plex', {
                    'token': self._token,
                    'active_server': active,
                })
            return True, None, libraries
        except Exception as e:
            return False, str(e), None

    # -- Libraries --

    def fetch_libraries(self, server_name: str, server_url: str | None = None) -> tuple[list | None, str | None, str | None]:
        # A setup preview must test the selected connection, not reuse an earlier
        # connection or report saved libraries as a successful live connection.
        with self._connection_lock:
            generation = self._removal_generation
            token = self._token
            self._server_conn = None
            self._server_conn_name = None
            self._preview = None
            if server_url and server_url not in {c['url'] for c in self.get_connections(server_name)}:
                return None, None, 'Choose a connection listed for this server.'
        try:
            if server_url:
                server = PlexServer(server_url, token, timeout=self._timeout())
            else:
                server = self._get_server(server_name, preview=True)
            if server is None:
                return None, None, 'Server not found'
            libraries = [
                {'title': section.title, 'type': section.type}
                for section in server.library.sections()
            ]
            with self._connection_lock:
                if self._removal_generation != generation:
                    return None, None, 'Media connection changed.'
                self._server_conn = server
                self._server_conn_name = server_name
                self._preview = (server_name, token, server._baseurl)
            return libraries, token, None
        except Exception as e:
            with self._connection_lock:
                if self._removal_generation == generation:
                    self._server_conn = None
                    self._server_conn_name = None
            logger.warning("Could not load Plex libraries for '%s': %s", server_name, e)
            return None, None, 'Could not load libraries. Check the connection and Plex account access.'

    # -- Active Server --

    def save_active_server(self, server: str, token: str, libraries: list | None = None, server_url: str | None = None) -> tuple[bool, str | None]:
        with self._connection_lock:
            if not token and self._preview and self._preview[0] == server:
                _, token, server_url = self._preview
            if not server or not token:
                return False, 'Connect to a Plex server before saving.'
            if not server_url and self._server_conn_name == server and self._server_conn:
                server_url = getattr(self._server_conn, '_baseurl', None)
            self.clear_movies_cache()
            self.clear_shows_cache()
            self._server_conn = None
            self._server_conn_name = None
            self._preview = None
            self._active_server = {
                'server': server,
                'token': token,
                'libraries': libraries if isinstance(libraries, list) else [],
            }
            if server_url:
                self._active_server['serverUrl'] = server_url
            self._token = token
            config_store.put('plex', {
                'token': token,
                'active_server': self._active_server,
            })
        return True, None

    def get_active_server(self) -> dict | None:
        if self._active_server:
            return self._active_server
        return None

    def remove_active_server(self) -> None:
        with self._connection_lock:
            config_store.remove('plex')
            self._removal_generation += 1
            self._active_server = None
            self._pin = None
            self._token = None
            self._preview = None
            self._resources = {}
            self._server_conn = None
            self._server_conn_name = None
            self.clear_movies_cache()
            self.clear_shows_cache()

    # -- Movies --

    def clear_movies_cache(self) -> None:
        with self._movies_cache_lock:
            self._movies_cache = {}

    def get_movies(self, library_name: str) -> tuple[list[dict] | None, str | None]:
        inventory, error = self.get_movie_inventory(library_name)
        return (list(inventory['movies']) if inventory is not None else None), error

    def get_movie_inventory(self, library_name: str, *, refresh: bool = False) -> tuple[dict | None, str | None]:
        with self._movies_cache_lock:
            connection = self._active_server
            cached = self._movies_cache.get(library_name)
        if cached is not None and not refresh:
            return cached, None

        if not connection:
            return None, 'No active server'

        server = self._get_server(connection['server'])
        if server is None:
            return None, 'Server not found'

        try:
            library = server.library.section(library_name)
            builder = movie_store.Inventory()

            def convert(movie):
                imdb_id = None
                tmdb_id = None
                tvdb_id = None

                if hasattr(movie, 'guids') and movie.guids:
                    for guid in movie.guids:
                        gid = guid.id
                        if gid.startswith('imdb://'):
                            imdb_id = gid[7:]
                        elif gid.startswith('tmdb://'):
                            try:
                                tmdb_id = int(gid[7:])
                            except ValueError:
                                pass
                        elif gid.startswith('tvdb://'):
                            tvdb_id = gid[7:]

                image_url = None
                if movie.thumb:
                    image_url = poster_url('plex', connection.get('serverUrl') or server._baseurl,
                                            connection.get('token', ''), thumb=movie.thumb)

                return {
                    'name': movie.title,
                    'year': movie.year,
                    'overview': getattr(movie, 'summary', ''),
                    'posterUrl': image_url,
                    'imdbId': imdb_id,
                    'tmdbId': tmdb_id,
                    'tvdbId': tvdb_id,
                }

            for page, _ in plex_pages(server, library, 'movie', lambda: None, item_limit=None):
                builder.add(page, lambda item: item.ratingKey, convert)

            with self._movies_cache_lock:
                if self._active_server is not connection:
                    return None, "Media connection changed."
                inventory = builder.result()
                self._movies_cache[library_name] = inventory

            return inventory, None

        except Exception as e:
            return None, str(e)

    @property
    def movies_cache(self) -> dict:
        with self._movies_cache_lock:
            return dict(self._movies_cache)

    # -- TV Shows --

    def clear_shows_cache(self) -> None:
        with self._shows_cache_lock:
            self._shows_cache = {}

    def get_shows(self, library_name: str, *, fresh: bool = False) -> tuple[list[dict] | None, str | None]:
        """Fetch TV shows (with TheTVDB IDs) from a library, cached per library."""
        inventory, error = self.get_show_inventory(library_name, refresh=fresh, cache_result=not fresh)
        return (list(inventory['shows']) if inventory is not None else None), error

    def get_show_inventory(self, library_name: str, *, refresh: bool = False,
                           cache_result: bool = True) -> tuple[dict | None, str | None]:
        with self._shows_cache_lock:
            connection = self._active_server
            cached = self._shows_cache.get(library_name)
        if cached is not None and not refresh:
            return cached, None

        if not connection:
            return None, 'No active server'

        server = self._get_server(connection['server'])
        if server is None:
            return None, 'Server not found'

        try:
            library = server.library.section(library_name)
            builder = tv_store.Inventory()

            def convert(show):
                imdb_id = None
                tmdb_id = None
                tvdb_id = None

                if hasattr(show, 'guids') and show.guids:
                    for guid in show.guids:
                        gid = guid.id
                        if gid.startswith('imdb://'):
                            imdb_id = gid[7:]
                        elif gid.startswith('tmdb://'):
                            try:
                                tmdb_id = int(gid[7:])
                            except ValueError:
                                pass
                        elif gid.startswith('tvdb://'):
                            try:
                                tvdb_id = int(gid[7:])
                            except ValueError:
                                pass

                image_url = None
                if show.thumb:
                    image_url = poster_url('plex', connection.get('serverUrl') or server._baseurl,
                                            connection.get('token', ''), thumb=show.thumb)

                return {
                    'serverId': str(show.ratingKey),
                    'name': show.title,
                    'year': show.year,
                    'overview': getattr(show, 'summary', ''),
                    'posterUrl': image_url,
                    'imdbId': imdb_id,
                    'tmdbId': tmdb_id,
                    'tvdbId': tvdb_id,
                }

            for page, _ in plex_pages(server, library, 'show', lambda: None, item_limit=None):
                builder.add(map(convert, page))
            inventory = builder.result()
            with self._shows_cache_lock:
                if self._active_server is not connection:
                    return None, "Media connection changed."
                if cache_result:
                    self._shows_cache[library_name] = inventory

            return inventory, None

        except Exception as e:
            return None, str(e)


    def get_library_episodes(self, library_name: str, *, sink=None):
        active = self.get_active_server()
        server = self._get_server(active['server']) if active else None
        if server is None:
            return None, 'No active Plex server'
        library = server.library.section(library_name)
        if sink is not None:
            for page, _ in plex_pages(server, library, 'episode', lambda: None, item_limit=None):
                sink.items({
                    'Id': ep.ratingKey,
                    'SeriesId': str(ep.grandparentRatingKey) if ep.grandparentRatingKey is not None else None,
                    'ParentIndexNumber': ep.parentIndex,
                    'IndexNumber': ep.index,
                } for ep in page)
            return {}, None
        episodes = {}
        for episode in library.search(libtype='episode'):
            if episode.grandparentRatingKey is None:
                return None, 'An episode did not have a series ID'
            show_id = str(episode.grandparentRatingKey)
            if episode.parentIndex is None or episode.index is None:
                episodes[show_id] = None
                continue
            owned = episodes.setdefault(show_id, set())
            if owned is not None:
                owned.add((episode.parentIndex, episode.index))
        return episodes, None

    @property
    def shows_cache(self) -> dict:
        with self._shows_cache_lock:
            return dict(self._shows_cache)
