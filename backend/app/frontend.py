import os
import re

from flask import request, send_from_directory
from werkzeug.security import safe_join

_HASHED_ASSET = re.compile(r'[^/]+-[A-Z0-9]{8}\.(?:js|css)')


def serve_frontend(dist_dir, path):
    file_path = safe_join(dist_dir, path)
    if not path or not file_path or not os.path.isfile(file_path):
        return send_from_directory(dist_dir, 'index.html')

    fingerprinted = _HASHED_ASSET.fullmatch(path) is not None
    has_gzip = fingerprinted and os.path.isfile(f'{file_path}.gz')
    use_gzip = has_gzip and request.accept_encodings['gzip'] > 0
    response = send_from_directory(
        dist_dir, f'{path}.gz' if use_gzip else path,
        download_name=path.rsplit('/', 1)[-1], max_age=31536000 if fingerprinted else None,
    )
    if has_gzip:
        response.vary.add('Accept-Encoding')
    if use_gzip:
        response.headers['Content-Encoding'] = 'gzip'
    if fingerprinted:
        response.cache_control.public = None
        response.cache_control.private = True
        response.cache_control.immutable = True
    return response
