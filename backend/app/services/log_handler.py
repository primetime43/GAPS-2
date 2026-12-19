import logging
import os
import threading
import traceback
from collections import deque
from datetime import datetime, timezone

from app.services.redaction import redact_sensitive_text


def _redacted_record(*args, **kwargs):
    record = logging.LogRecord(*args, **kwargs)
    record.msg = redact_sensitive_text(record.getMessage())
    record.args = ()
    if record.exc_info:
        record.exc_text = redact_sensitive_text(''.join(traceback.format_exception(*record.exc_info)).rstrip())
        record.exc_info = None
    if record.stack_info:
        record.stack_info = redact_sensitive_text(record.stack_info)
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
            'message': redact_sensitive_text(self.format(record)),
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
