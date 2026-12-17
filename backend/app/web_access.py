import hmac
import os
from urllib.parse import urlsplit

from flask import abort, request


def configure_web_access(app):
    password = os.environ.get('GAPS_HTTP_PASSWORD', '')
    bind_address = os.environ.get('GAPS_BIND_ADDRESS')
    if os.environ.get('APP_INSTALL_TYPE') == 'docker' and not bind_address and not password:
        raise RuntimeError('Set GAPS_BIND_ADDRESS to match the Docker port mapping, or configure GAPS_HTTP_PASSWORD.')
    if bind_address is None:
        bind_address = '127.0.0.1'
    if bind_address not in ('127.0.0.1', '::1', '[::1]', 'localhost') and not password:
        raise RuntimeError('Set GAPS_HTTP_PASSWORD before publishing GAPS on a non-loopback address.')
    if not password:
        app.config['TRUSTED_HOSTS'] = ['localhost', '127.0.0.1', '[::1]']

    @app.before_request
    def check_web_access():
        if request.path == '/api' or request.path.startswith('/api/'):
            site = request.headers.get('Sec-Fetch-Site')
            origin = request.headers.get('Origin')
            if site in ('cross-site', 'same-site') or (not site and origin and not same_host(origin)):
                abort(403)

        if password:
            auth = request.authorization
            if not (auth and auth.type == 'basic' and auth.username == 'gaps' and auth.password
                    and hmac.compare_digest(auth.password.encode(), password.encode())):
                return 'Authentication required.', 401, {
                    'WWW-Authenticate': 'Basic realm="GAPS 2", charset="UTF-8"',
                    'Cache-Control': 'no-store',
                }
        return None


def same_host(origin):
    try:
        parsed = urlsplit(origin)
        return parsed.scheme in ('http', 'https') and parsed.netloc.lower() == request.host.lower()
    except ValueError:
        return False
