from flask import Blueprint, jsonify, request, current_app
from app.services.redaction import redact_sensitive_text
from app.services.secret_fields import keep_stored_secret, mask_secret

notifications_bp = Blueprint('notifications', __name__)
_SECRETS = {'discord': ('webhook_url',), 'telegram': ('bot_token',), 'email': ('username', 'password')}


def _mask_settings(service, settings):
    return {key: mask_secret(value) if key in _SECRETS[service] else value for key, value in settings.items()}


@notifications_bp.route('', methods=['GET'])
def get_config():
    config = current_app.notification_service.get_config()
    return jsonify({service: _mask_settings(service, settings) for service, settings in config.items()})


@notifications_bp.route('/<service>', methods=['POST'])
def save_config(service):
    if service not in ('discord', 'telegram', 'email'):
        return jsonify(error='Unknown service'), 400

    data = request.get_json() or {}
    if not isinstance(data, dict):
        return jsonify(error='Notification settings must be an object.'), 400
    if service != 'email':
        saved = current_app.notification_service.get_config()[service]
        data = {key: keep_stored_secret(data.get(key, value), value) if key in _SECRETS[service] else data.get(key, value)
                for key, value in saved.items()}
    try:
        saved = current_app.notification_service.save_config(service, data)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    if service == 'email':
        return jsonify(message='Email settings saved', email=_mask_settings(service, saved))
    return jsonify(message=f'{service.title()} settings saved')


@notifications_bp.route('/<service>/test', methods=['POST'])
def test_notification(service):
    if service not in ('discord', 'telegram', 'email'):
        return jsonify(error='Unknown service'), 400

    success, msg = current_app.notification_service.test(service)
    if success:
        return jsonify(message='Test notification sent!')
    return jsonify(error=redact_sensitive_text(msg)), 400
