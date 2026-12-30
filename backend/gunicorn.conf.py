"""Gunicorn loads this file from the production working directory."""

import threading


def worker_exit(server, worker):
    # Gunicorn has drained HTTP requests, but background jobs can still be
    # inside SQLite (including Python generators passed to executemany).
    # Drain them before interpreter teardown. The master enforces its normal
    # graceful shutdown timeout if a provider or a scan is stuck.
    scheduler = getattr(getattr(worker, 'wsgi', None), 'schedule_service', None)
    try:
        if scheduler is not None:
            scheduler.shutdown()
    finally:
        for thread in threading.enumerate():
            if thread.name.startswith('gaps-') and thread is not threading.current_thread():
                thread.join()
