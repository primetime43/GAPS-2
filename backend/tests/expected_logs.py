"""Capture only the diagnostics of faults deliberately injected by a test."""
import logging
from contextlib import contextmanager
from fnmatch import fnmatchcase


@contextmanager
def expected_logs(name, *messages, level='WARNING', cause=None):
    """Match complete messages on one logger and replay them if the test fails."""
    logger = logging.getLogger(name)
    captured = []

    def keep(record):
        if record.levelname != level or record.stack_info:
            return True
        error = record.exc_info[1] if record.exc_info else None
        detail = f'{type(error).__name__}: {error}' if error is not None else None
        if detail != cause:
            return True
        message = record.getMessage()
        if not any(fnmatchcase(message, pattern) for pattern in messages):
            return True
        captured.append(record)
        return False

    completed = False
    logger.addFilter(keep)
    try:
        yield
        completed = True
    finally:
        logger.removeFilter(keep)
        if not completed:
            for record in captured:
                logger.handle(record)


def expected_storage(operation, category, sqlite=None):
    return expected_logs(
        'app.services.storage_errors',
        f'operation={operation} category={category} sqlite={sqlite} errno=None http=None',
    )
