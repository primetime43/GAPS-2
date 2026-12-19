from flask import has_request_context, request
from flask.json.provider import DefaultJSONProvider

from app.services.redaction import redact_text_field


class ApiJsonProvider(DefaultJSONProvider):
    """Redact API error fields before JSON serialization, including status responses."""

    def response(self, *args, **kwargs):
        if has_request_context() and request.path.startswith('/api/'):
            if not args and 'error' in kwargs:
                kwargs = redact_text_field(kwargs, 'error')
            elif not kwargs and len(args) == 1 and isinstance(args[0], dict):
                args = (redact_text_field(args[0], 'error'),)
        return super().response(*args, **kwargs)
