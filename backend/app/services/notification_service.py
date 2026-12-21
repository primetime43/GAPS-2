import logging
import smtplib
import ssl
import threading
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import requests
from app.services import config_store
from app.services.secret_fields import MASKED_SECRET, keep_stored_secret

logger = logging.getLogger(__name__)

CONFIG_KEY = 'notifications'
_CONFIG_LOCK = threading.Lock()
_SMTP_CREDENTIALS = ('username', 'password')
_EMAIL_DEFAULTS = {
    'enabled': False,
    'smtp_host': '',
    'smtp_port': 587,
    'username': '',
    'password': '',
    'from_addr': '',
    'to_addr': '',
}


def _email_settings(saved: dict) -> dict:
    settings = {key: saved.get(key, default) for key, default in _EMAIL_DEFAULTS.items()}
    port = settings['smtp_port']
    try:
        settings['smtp_port'] = int(port) if isinstance(port, str) else port
    except ValueError:
        pass  # Keep invalid legacy settings visible so they can be corrected.
    relay = settings['smtp_port'] == 25 and not any(settings[key] for key in _SMTP_CREDENTIALS)
    settings['smtp_security'] = saved.get('smtp_security', 'none' if relay else 'starttls')
    return settings


def _validate_smtp_transport(settings: dict) -> None:
    port = settings['smtp_port']
    mode = settings['smtp_security']
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('SMTP port must be an integer from 1 to 65535.')
    if mode not in ('none', 'starttls', 'tls'):
        raise ValueError('Select a valid SMTP security mode.')
    username, password = (settings[key] for key in _SMTP_CREDENTIALS)
    if not isinstance(username, str) or not isinstance(password, str):
        raise ValueError('SMTP username and password must be text.')
    if mode == 'none' and (username or password):
        raise ValueError('SMTP authentication requires TLS. Select STARTTLS or implicit TLS, or clear both credentials.')
    if bool(username) != bool(password):
        raise ValueError('Enter both the SMTP username and password, or leave both empty.')


def _email_update(saved: dict, update: dict) -> dict:
    previous = _email_settings(saved)
    email = _email_settings({**saved, **update})
    if not isinstance(email['smtp_host'], str):
        raise ValueError('SMTP host must be text.')
    email['smtp_host'] = email['smtp_host'].strip()
    for key in _SMTP_CREDENTIALS:
        email[key] = keep_stored_secret(email[key], previous[key])

    reused = {key for key in _SMTP_CREDENTIALS if previous[key] and update.get(key, MASKED_SECRET) == MASKED_SECRET}
    destination_changed = (
        email['smtp_host'].lower() != str(previous['smtp_host']).strip().lower()
        or email['smtp_port'] != previous['smtp_port']
    )
    if destination_changed and reused:
        raise ValueError('Re-enter the SMTP username and password after changing the host or port.')
    if email['username'] != previous['username'] and 'password' in reused:
        raise ValueError('Re-enter the SMTP password after changing the username.')
    _validate_smtp_transport(email)
    return email


class NotificationService:
    def __init__(self):
        pass

    def get_config(self) -> dict:
        saved = config_store.get(CONFIG_KEY, {})
        return {
            'discord': {
                'enabled': saved.get('discord', {}).get('enabled', False),
                'webhook_url': saved.get('discord', {}).get('webhook_url', ''),
            },
            'telegram': {
                'enabled': saved.get('telegram', {}).get('enabled', False),
                'bot_token': saved.get('telegram', {}).get('bot_token', ''),
                'chat_id': saved.get('telegram', {}).get('chat_id', ''),
            },
            'email': _email_settings(saved.get('email', {})),
        }

    def save_config(self, service: str, config: dict) -> dict:
        with _CONFIG_LOCK:
            saved = config_store.get(CONFIG_KEY, {})
            if service == 'email':
                config = _email_update(saved.get('email', {}), config)
            saved[service] = config
            config_store.put(CONFIG_KEY, saved)
        return config

    def test(self, service: str) -> tuple[bool, str]:
        """Send a test notification."""
        return self.notify(service, 'GAPS Test', 'This is a test notification from GAPS 2.')

    def notify_scan_results(
        self, gaps_count: int, collections_count: int, library: str, media_type: str = 'movie', *,
        checked_items: int = 0, unchecked_items: int = 0, provider: str | None = None,
    ) -> None:
        """Send scan results to all enabled services."""
        item = 'shows' if media_type == 'tv' else 'movies'
        group = 'franchises' if media_type == 'tv' else 'collections'
        if unchecked_items:
            title = 'GAPS Scan Completed with Warnings'
            scope = 'Movie'
            if media_type == 'tv':
                scope = 'TV franchise' if provider == 'tvdb' else 'TV recommendation'
            message = (
                f'{scope} scan for "{library}"\n'
                f'{item.capitalize()} involved: {checked_items + unchecked_items}\n'
                f'{item.capitalize()} checked: {checked_items}\n'
                f'{item.capitalize()} that could not be checked: {unchecked_items}\n'
                f'Verified missing {item} matching notification filters: {gaps_count}'
            )
        elif gaps_count == 0:
            title = 'GAPS Scan Complete'
            message = f'No missing {item} found in "{library}". Your {group[:-1]} library is complete!'
        else:
            title = f'GAPS Found {gaps_count} Missing {item.capitalize()}'
            message = f'Found {gaps_count} missing {item} across {collections_count} {group} in "{library}".'

        config = self.get_config()
        for service in ('discord', 'telegram', 'email'):
            if not config[service].get('enabled'):
                continue
            try:
                ok, detail = self.notify(service, title, message)
                if ok:
                    logger.info("Sent %s notification for scan results", service)
                else:
                    logger.warning("Failed to send %s notification: %s", service, detail)
            except Exception as e:
                logger.warning("Failed to send %s notification: %s", service, e)

    def email_tv_completeness(self, incomplete_count: int, unchecked_count: int, libraries: str) -> None:
        if not self.get_config()['email']['enabled']:
            return
        title = 'GAPS TV Completeness Report'
        message = f'Incomplete TV shows: {incomplete_count}\nLibraries: {libraries}'
        if unchecked_count:
            message += f'\nShows that could not be checked: {unchecked_count}'
        ok, detail = self.notify('email', title, message)
        if not ok:
            logger.warning("Failed to send TV completeness report: %s", detail)

    def notify(self, service: str, title: str, message: str) -> tuple[bool, str]:
        config = self.get_config()
        svc_config = config.get(service, {})

        if service == 'discord':
            return self._send_discord(svc_config, title, message)
        elif service == 'telegram':
            return self._send_telegram(svc_config, title, message)
        elif service == 'email':
            return self._send_email(svc_config, title, message)
        return False, 'Unknown service'

    def _send_discord(self, config: dict, title: str, message: str) -> tuple[bool, str]:
        url = config.get('webhook_url', '')
        if not url:
            return False, 'No webhook URL configured'

        payload = {
            'embeds': [{
                'title': title,
                'description': message,
                'color': 48268,  # #00bc8c
            }]
        }
        try:
            resp = requests.post(url, json=payload, timeout=10)
            if resp.status_code == 204:
                return True, 'Sent'
            return False, f'Discord returned status {resp.status_code}'
        except Exception as e:
            return False, str(e)

    def _send_telegram(self, config: dict, title: str, message: str) -> tuple[bool, str]:
        bot_token = config.get('bot_token', '')
        chat_id = config.get('chat_id', '')
        if not bot_token or not chat_id:
            return False, 'Bot token and chat ID are required'

        text = f'*{title}*\n{message}'
        try:
            resp = requests.post(
                f'https://api.telegram.org/bot{bot_token}/sendMessage',
                json={'chat_id': chat_id, 'text': text, 'parse_mode': 'Markdown'},
                timeout=10,
            )
            data = resp.json()
            if data.get('ok'):
                return True, 'Sent'
            return False, data.get('description', 'Unknown error')
        except Exception as e:
            return False, str(e)

    def _send_email(self, config: dict, title: str, message: str) -> tuple[bool, str]:
        try:
            _validate_smtp_transport(config)
        except ValueError as error:
            return False, str(error)

        host, port, mode = config['smtp_host'], config['smtp_port'], config['smtp_security']
        username, password = (config[key] for key in _SMTP_CREDENTIALS)
        from_addr, to_addr = config['from_addr'], config['to_addr']

        if not all([host, from_addr, to_addr]):
            return False, 'SMTP host, from address, and to address are required'

        try:
            msg = MIMEMultipart()
            msg['From'] = from_addr
            msg['To'] = to_addr
            msg['Subject'] = title
            msg.attach(MIMEText(message, 'plain'))

            context = ssl.create_default_context() if mode != 'none' else None
            connection = (smtplib.SMTP_SSL(host, port, timeout=10, context=context) if mode == 'tls'
                          else smtplib.SMTP(host, port, timeout=10))
            with connection as server:
                if mode == 'starttls':
                    server.starttls(context=context)
                if username:
                    server.login(username, password)
                server.sendmail(from_addr, to_addr, msg.as_string())
            return True, 'Sent'
        except ssl.SSLCertVerificationError:
            return False, 'SMTP certificate verification failed. Check the hostname and certificate trust.'
        except ssl.SSLError:
            return False, 'SMTP TLS negotiation failed. Check the security mode and port.'
        except smtplib.SMTPNotSupportedError:
            return False, 'The SMTP server does not support the requested security mode or authentication.'
        except smtplib.SMTPAuthenticationError as error:
            return False, f'SMTP authentication failed (code {error.smtp_code}).'
        except smtplib.SMTPRecipientsRefused:
            return False, 'The SMTP server rejected the recipient address.'
        except smtplib.SMTPResponseException as error:
            return False, f'The SMTP server rejected the request (code {error.smtp_code}).'
        except TimeoutError:
            return False, 'The SMTP connection timed out. Check the host and port.'
        except (OSError, smtplib.SMTPException):
            return False, 'Could not connect to the SMTP server or deliver the message. Check the email settings.'
        except (TypeError, ValueError):
            return False, 'Invalid SMTP settings or email address.'
