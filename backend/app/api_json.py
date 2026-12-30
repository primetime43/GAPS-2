import gzip

from flask import has_request_context, jsonify, request
from flask.json.provider import DefaultJSONProvider

from app.services.redaction import redact_text_field


def result_page(data):
    """Negotiate compression only for bounded, already serialized result pages."""
    response = jsonify(data)
    if 16384 <= response.content_length <= 2 * 1024 * 1024:
        response.vary.add('Accept-Encoding')
        if request.accept_encodings['gzip'] > 0:
            packed = gzip.compress(response.get_data(), compresslevel=1, mtime=0)
            if len(packed) < response.content_length:
                response.set_data(packed)
                response.headers['Content-Encoding'] = 'gzip'
    return response


class ApiJsonProvider(DefaultJSONProvider):
    """Redact API error fields before JSON serialization, including status responses."""

    def response(self, *args, **kwargs):
        if has_request_context() and request.path.startswith('/api/'):
            if not args and 'error' in kwargs:
                kwargs = redact_text_field(kwargs, 'error')
            elif not kwargs and len(args) == 1 and isinstance(args[0], dict):
                args = (redact_text_field(args[0], 'error'),)
        return super().response(*args, **kwargs)
