import re

_URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_REQUEST_QUERY = re.compile(r'(/[^\s"\'?]+)\?[^\s"\']+')
_SECRET_PATH = re.compile(r'/(?:bot[0-9]+:[A-Za-z0-9_-]+|(?:api/)?webhooks/[0-9]+/[A-Za-z0-9_-]+)')
_SECRET = re.compile(
    r'''(?ix)
    (?P<label>\b(?:authorization|proxy-authorization|(?:x[-_])?(?:plex[-_]|emby[-_]|mediabrowser[-_])?token|
        (?:x[-_])?api[-_]?key|access[-_]?token|refresh[-_]?token|bot[-_]?token|(?:smtp[-_])?password|
        webhook[-_]?url|pin)(?:["'])?\s*[:=]\s*)
    (?P<value>"[^"]*"|'[^']*'|(?:bearer\s+|basic\s+)?(?:\[(?:URL\s+|credential\s+)?redacted\]|[^\s,;&#}\]])+)
    '''
)
_KNOWN_FIELDS = {'api_key', 'tmdb_api_key', 'apiKey', 'token', 'bot_token', 'webhook_url', 'password', 'pin'}
_configured_secrets: tuple[str, ...] = ()


def remember_configured_secrets(config: dict) -> None:
    global _configured_secrets
    values = set()
    pending = [config]
    while pending:
        for key, value in pending.pop().items():
            if key in _KNOWN_FIELDS and isinstance(value, str) and len(value) >= 4:
                values.add(value)
            elif isinstance(value, dict):
                pending.append(value)
    _configured_secrets = tuple(sorted(values, key=len, reverse=True))


def redact_sensitive_text(value: str) -> str:
    for secret in _configured_secrets:
        value = value.replace(secret, '[redacted]')
    value = _URL.sub('[URL redacted]', value)
    value = _SECRET_PATH.sub('/[credential redacted]', value)
    value = _REQUEST_QUERY.sub(r'\1?[redacted]', value)
    return _SECRET.sub(r'\g<label>[redacted]', value)


def redact_text_field(data: dict, key: str) -> dict:
    """Redact a diagnostic field without mutating its source or other payload data."""
    text = data.get(key) if isinstance(data, dict) else None
    if isinstance(text, str) and text:
        return {**data, key: redact_sensitive_text(text)}
    return data
