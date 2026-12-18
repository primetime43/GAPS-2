import logging
import hashlib
import re
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack
from itertools import chain
from urllib.parse import urlencode, urlsplit

import requests as http_requests
from flask import Blueprint, jsonify, request, current_app, Response

from app.services.media_servers import media_service_for
from app.services.poster_urls import POSTER_HEIGHT, POSTER_WIDTH, poster_scope

logger = logging.getLogger(__name__)

libraries_bp = Blueprint('libraries', __name__)

# ---------- In-memory LRU image cache ----------
_IMAGE_CACHE_MAX = 200
_IMAGE_CACHE_BYTES = 32 * 1024 * 1024
_IMAGE_MAX_BYTES = 8 * 1024 * 1024
_IMAGE_CACHE_TTL = 3600  # 1 hour

_image_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
_image_cache_lock = threading.Lock()
_image_http = threading.local()
_PLEX_THUMB = re.compile(r'/library/metadata/[0-9]+/(?:thumb|art|banner)(?:/[0-9]+)?')
_ITEM_VALUE = re.compile(r'[A-Za-z0-9_-]{1,128}')


def _poster_session():
    """Reuse upstream connections per worker thread, without sharing cookies."""
    if not hasattr(_image_http, 'session'):
        _image_http.session = http_requests.Session()
        _image_http.session.trust_env = False
    return _image_http.session


def _cache_get(key: str) -> tuple[bytes, str] | None:
    with _image_cache_lock:
        entry = _image_cache.get(key)
        if entry is None:
            return None
        data, content_type, ts = entry
        if time.time() - ts > _IMAGE_CACHE_TTL:
            _image_cache.pop(key, None)
            return None
        _image_cache.move_to_end(key)
        return data, content_type


def _cache_put(key: str, data: bytes, content_type: str) -> None:
    with _image_cache_lock:
        _image_cache[key] = (data, content_type, time.time())
        _image_cache.move_to_end(key)
        size = sum(len(entry[0]) for entry in _image_cache.values())
        while len(_image_cache) > _IMAGE_CACHE_MAX or size > _IMAGE_CACHE_BYTES:
            _, removed = _image_cache.popitem(last=False)
            size -= len(removed[0])


def _image_type(data):
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    if data[4:12] in (b'ftypavif', b'ftypavis'):
        return 'image/avif'
    return None


def _bounded_image_chunks(response):
    size = 0
    deadline = time.monotonic() + 15
    for chunk in response.iter_content(chunk_size=65536):
        size += len(chunk)
        if size > _IMAGE_MAX_BYTES or time.monotonic() > deadline:
            raise ValueError('Poster exceeds the download limit')
        if chunk:
            yield chunk


def _image_parts(response):
    declared = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    declared = 'image/jpeg' if declared == 'image/jpg' else declared
    length = response.headers.get('Content-Length', '')
    if length.isdecimal() and int(length) > _IMAGE_MAX_BYTES:
        return None
    if declared not in ('', 'application/octet-stream', 'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif'):
        return None
    chunks = _bounded_image_chunks(response)
    prefix = bytearray()
    for chunk in chunks:
        prefix.extend(chunk)
        if len(prefix) >= 12:
            break
    content_type = _image_type(prefix)
    if not content_type or declared not in ('', 'application/octet-stream', content_type):
        return None
    return chain((bytes(prefix),), chunks), content_type


def _poster_response(data, content_type, cache_control):
    return Response(data, content_type=content_type,
                    headers={'Cache-Control': cache_control, 'X-Content-Type-Options': 'nosniff'})


def _proxy_poster_response(upstream, cache_control, cache_key):
    with ExitStack() as cleanup:
        cleanup.callback(upstream.close)
        image = _image_parts(upstream) if upstream.status_code == 200 else None
        if image is None:
            return Response('Image not found', status=404, headers={'Cache-Control': 'no-store'})
        chunks, content_type = image
        encoding = upstream.headers.get('Content-Encoding', '').strip().lower()
        if cache_key is not None or encoding not in ('', 'identity'):
            data = b''.join(chunks)
            if cache_key is not None:
                _cache_put(cache_key, data, content_type)
            return _poster_response(data, content_type, cache_control)

        body_cleanup = cleanup.pop_all()

        def stream():
            with body_cleanup:
                yield from chunks

        response = _poster_response(stream(), content_type, cache_control)
        response.call_on_close(body_cleanup.close)
        return response


def _get_service(source: str):
    """Get the media server service by source name."""
    return media_service_for(current_app, source)


@libraries_bp.route('/movies', methods=['GET'])
def get_movies():
    library_name = request.args.get('library_name')
    source = request.args.get('source', 'plex')

    if not library_name:
        return jsonify(error='library_name parameter is required'), 400

    service = _get_service(source)
    movies, error = service.get_movies(library_name)
    if error:
        return jsonify(error=error), 500
    return jsonify(movies=movies)


@libraries_bp.route('/shows', methods=['GET'])
def get_shows():
    library_name = request.args.get('library_name')
    source = request.args.get('source', 'plex')

    if not library_name:
        return jsonify(error='library_name parameter is required'), 400

    service = _get_service(source)
    shows, error = service.get_shows(library_name)
    if error:
        return jsonify(error=error), 500
    return jsonify(shows=shows)


@libraries_bp.route('/image-proxy', methods=['GET'])
def image_proxy():
    """Proxy poster images from media servers to avoid exposing API keys in browser."""
    source = request.args.get('source', '')
    item_id = request.args.get('itemId', '')
    thumb = request.args.get('thumb', '')
    version = request.args.get('v', '')
    image_tag = request.args.get('tag', '')

    if not source or (not item_id and not thumb):
        return jsonify(error='Missing parameters'), 400
    if source == 'plex' and not _PLEX_THUMB.fullmatch(thumb):
        return jsonify(error='Invalid Plex poster path'), 400
    if source in ('emby', 'jellyfin') and (
        not _ITEM_VALUE.fullmatch(item_id) or (image_tag and not _ITEM_VALUE.fullmatch(image_tag))
    ):
        return jsonify(error='Invalid poster item or tag'), 400

    # Check if server-side image cache is enabled
    from app.services import config_store
    prefs = config_store.get('preferences', {})
    use_cache = prefs.get('imageCacheEnabled', False)

    try:
        fallback_url = None
        if source == 'plex':
            service = current_app.plex_service
            active = service.get_active_server()
            if not active:
                return jsonify(error='No active server'), 404
            token = active.get('token', '')
            # For Plex, use the stored server URL or try to get it from the connection
            server_url = active.get('serverUrl', '')
            cached = service._server_conn if not server_url else None
            if cached and service._server_conn_name == active['server'] and cached._token == token:
                server_url = cached._baseurl
            if not server_url:
                return jsonify(error='No server URL'), 404
            fallback_url = f"{server_url.rstrip('/')}{thumb}"
            url = f"{server_url.rstrip('/')}/photo/:/transcode?" + urlencode({
                'url': thumb, 'width': POSTER_WIDTH, 'height': POSTER_HEIGHT,
                'minSize': 0, 'upscale': 0,
            })
            headers = {'X-Plex-Token': token}

        elif source in ('jellyfin', 'emby'):
            service = current_app.jellyfin_service if source == 'jellyfin' else current_app.emby_service
            connection = service.connection_snapshot()
            if not connection:
                return jsonify(error='Not connected'), 404
            server_url = connection.base_url
            token = connection.api_key
            # These providers already returned thumbnails; keep their existing
            # size while adding versioned browser caching.
            params = {'maxHeight': 300}
            if image_tag:
                params['tag'] = image_tag
            url = f"{server_url}/Items/{item_id}/Images/Primary?" + urlencode(params)
            headers = service.connection_headers(token)

        else:
            return jsonify(error='Unknown source'), 400

        base = urlsplit(server_url)
        if base.scheme not in ('https', 'http') or not base.hostname or base.username is not None or base.query or base.fragment:
            return jsonify(error='Invalid configured server URL'), 400

        # Only versioned URLs may be reused without revalidation. Old URLs keep
        # their no-cache behavior; stale URLs must not cache a different server's
        # image under a previous connection's version.
        scope = poster_scope(source, server_url, token)
        if version and version != scope:
            return Response('Poster connection changed', status=404, headers={'Cache-Control': 'no-store'})
        cache_control = 'private, max-age=3600' if version else 'private, no-cache'

        # Item IDs are only unique within a server. Scope cached artwork to the
        # connection/credentials as well, without keeping credentials in keys.
        cache_key = None
        if use_cache:
            cache_key = hashlib.sha256(f'{source}:{url}:{headers}'.encode()).hexdigest()
            cached = _cache_get(cache_key)
            if cached:
                return _poster_response(*cached, cache_control)

        session = _poster_session()
        resp = session.get(url, headers=headers, timeout=10, stream=True, allow_redirects=False)
        # Older Plex servers may reject the resize endpoint. Keep artwork usable
        # by falling back to the original image in that case.
        if resp.status_code in (400, 404, 405, 501) and fallback_url:
            resp.close()
            resp = session.get(fallback_url, headers=headers, timeout=10, stream=True, allow_redirects=False)
        return _proxy_poster_response(resp, cache_control, cache_key)
    except (http_requests.RequestException, ValueError) as error:
        logger.warning("Image proxy failed for source=%s (%s)", source, type(error).__name__)
        return Response('Image not found', status=404, headers={'Cache-Control': 'no-store'})
