from urllib.parse import urlsplit

import requests

from app.services import config_store
from app.services.secret_fields import MASKED_SECRET


def _normalize_url(value: str | None) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ''
    if not isinstance(value, str):
        raise ValueError('Enter a valid HTTP or HTTPS server URL.')

    try:
        prepared = requests.PreparedRequest()
        prepared.prepare_url(value.strip(), None)
        url = urlsplit(prepared.url)
        port = url.port
    except (requests.RequestException, ValueError):
        raise ValueError('Enter a valid HTTP or HTTPS server URL.') from None
    if url.scheme not in ('http', 'https') or not url.hostname or url.query or url.fragment:
        raise ValueError('Enter an HTTP or HTTPS server URL with no query or fragment.')

    default_port = 443 if url.scheme == 'https' else 80
    authority = url.netloc.rsplit(':', 1)[0] if port == default_port else url.netloc
    return f"{url.scheme}://{authority}{url.path.rstrip('/')}"


def resolve_downloader_connection(config_key: str, url: str | None, api_key: str | None) -> tuple[str, str]:
    """Return a base URL and key, reusing the saved key only for its saved endpoint."""
    url = _normalize_url(url)
    if api_key is not None and not isinstance(api_key, str):
        raise ValueError('API key must be text.')
    api_key = (api_key or '').strip()
    masked = bool(api_key) and set(api_key) == set(MASKED_SECRET)
    path = urlsplit(url).path
    suffix = next((suffix for suffix in ('/api/v3', '/api') if path.endswith(suffix)), '')
    if not masked and not suffix:
        return url, api_key

    saved = config_store.get(config_key, {}) or {}
    try:
        saved_url = _normalize_url(saved.get('url'))
    except ValueError:
        saved_url = ''
    # Stored URLs are already base URLs, including base paths ending in /api.
    if suffix and url != saved_url:
        url = url.removesuffix(suffix)
    if masked:
        if not url or url != saved_url or not saved.get('api_key'):
            raise ValueError('Enter the API key for this server URL.')
        api_key = saved['api_key']
    return url, api_key


def request_downloader(method: str, url: str, api_key: str, *, headers=None, timeout=10, **kwargs) -> requests.Response:
    headers = {**(headers or {}), 'X-Api-Key': api_key}
    response = requests.request(method, url, headers=headers, timeout=timeout, allow_redirects=False, **kwargs)
    if 300 <= response.status_code < 400:
        raise requests.HTTPError(
            f'The server returned a redirect (HTTP {response.status_code}). Use the final server URL in Settings.'
        )
    return response
