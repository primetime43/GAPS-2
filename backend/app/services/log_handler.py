import logging
import os
import re
import threading
import traceback
from collections import deque
from datetime import datetime, timezone

_URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_REQUEST_QUERY = re.compile(r'(/[^\s"\'?]+)\?[^\s"\']+')
_SECRET_PATH = re.compile(r'/(?:bot[0-9]+:[A-Za-z0-9_-]+|(?:api/)?webhooks/[0-9]+/[A-Za-z0-9_-]+)')
_SECRET = re.compile(
    r'''(?ix)
    (?P<label>\b(?:authorization|proxy-authorization|(?:x[-_])?(?:plex[-_]|emby[-_]|mediabrowser[-_])?token|
        (?:x[-_])?api[-_]?key|access[-_]?token|refresh[-_]?token|bot[-_]?token|(?:smtp[-_])?password|
        webhook[-_]?url|pin)(?:["'])?\s*[:=]\s*)
    (?P<value>"[^"]*"|'[^']*'|(?:bearer\s+|basic\s+)?[^\s,;&#}\]]+)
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


def redact_log_text(value: str) -> str:
    for secret in _configured_secrets:
        value = value.replace(secret, '[redacted]')
    value = _URL.sub('[URL redacted]', value)
    value = _SECRET_PATH.sub('/[credential redacted]', value)
    value = _REQUEST_QUERY.sub(r'\1?[redacted]', value)
    return _SECRET.sub(r'\g<label>[redacted]', value)


def _redacted_record(*args, **kwargs):
    record = logging.LogRecord(*args, **kwargs)
    record.msg = redact_log_text(record.getMessage())
    record.args = ()
    if record.exc_info:
        record.exc_text = redact_log_text(''.join(traceback.format_exception(*record.exc_info)).rstrip())
        record.exc_info = None
    if record.stack_info:
        record.stack_info = redact_log_text(record.stack_info)
    return record


def configure_logging(production: bool) -> None:
    default = 'INFO' if production else 'DEBUG'
    level = os.environ.get('GAPS2_LOG_LEVEL', default).strip().upper()
    resolved_level = getattr(logging, level, None)
    if not isinstance(resolved_level, int):
        raise ValueError('GAPS2_LOG_LEVEL must name a Python logging level.')
    logging.setLogRecordFactory(_redacted_record)
    root = logging.getLogger()
    root.setLevel(resolved_level)
    log_handler.setFormatter(logging.Formatter('%(name)s - %(message)s'))
    root.addHandler(log_handler)


class BufferedLogHandler(logging.Handler):
    """A logging handler that stores log records in a fixed-size ring buffer."""

    def __init__(self, capacity: int = 500):
        super().__init__()
        self._buffer: deque[dict] = deque(maxlen=capacity)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        entry = {
            'timestamp': datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            'level': record.levelname,
            'logger': record.name,
            'message': redact_log_text(self.format(record)),
        }
        with self._lock:
            self._buffer.append(entry)

    def get_entries(self, level: str | None = None) -> list[dict]:
        """Return log entries, optionally filtered by minimum level."""
        with self._lock:
            entries = list(self._buffer)
        if level:
            min_level = getattr(logging, level.upper(), logging.DEBUG)
            entries = [e for e in entries if getattr(logging, e['level'], 0) >= min_level]
        return entries

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()


# Singleton instance
log_handler = BufferedLogHandler()
