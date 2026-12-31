from dataclasses import dataclass
import http.client
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.request
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]+')
_URL_RE = re.compile(r'https?://\S+')


class EmailDeliveryError(Exception):
    """Base exception for transactional email delivery errors."""

    def __init__(
        self,
        message='',
        *,
        status_code=None,
        provider_name='',
        is_retryable=False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.provider_name = provider_name
        self.is_retryable = is_retryable


class EmailProviderNotConfiguredError(EmailDeliveryError):
    """Raised when the configured email provider lacks required settings."""


class EmailProviderPermanentError(EmailDeliveryError):
    """Raised for invalid requests, auth failures, or rejected recipients that should not auto-retry."""


class EmailProviderTransientError(EmailDeliveryError):
    """Raised for quota, rate limit, upstream 5xx, or pre-send connectivity errors."""

    def __init__(self, message='', *, status_code=None, provider_name='', is_retryable=True):
        super().__init__(
            message,
            status_code=status_code,
            provider_name=provider_name,
            is_retryable=is_retryable,
        )


class EmailProviderUncertainOutcomeError(EmailDeliveryError):
    """Raised when HTTP acceptance outcome is ambiguous (timeout, cutoff, malformed 2xx)."""


@dataclass(frozen=True)
class EmailSendResult:
    provider_name: str
    message_id: str = ''
    accepted: bool = True


def _redact_secrets(text: str, secrets=()) -> str:
    cleaned = _URL_RE.sub('[redacted-url]', str(text or ''))
    for secret in secrets:
        secret_str = str(secret or '').strip()
        if secret_str:
            cleaned = cleaned.replace(secret_str, '[REDACTED]')
    return cleaned


def _sanitize_header_text(value: str, *, max_length: int = 255) -> str:
    raw = str(value or '')
    collapsed = _CONTROL_CHARS_RE.sub(' ', raw).strip()
    return collapsed[:max_length]


def validate_recipient_email(address: str, *, field_name: str = 'recipient') -> str:
    raw = str(address or '').strip()
    if not raw or any(ch in raw for ch in ('\r', '\n', '\x00')) or len(raw) > 254:
        raise EmailProviderPermanentError(f'Invalid {field_name} email address.')
    try:
        validate_email(raw)
    except ValidationError as exc:
        raise EmailProviderPermanentError(f'Invalid {field_name} email address.') from exc
    return raw


def build_otp_email_content(otp_code: str, expiry_minutes: int) -> tuple[str, str, str]:
    subject = 'ISRA MOBILES — Your Verification Code'
    text = (
        f'Your ISRA MOBILES verification code is {otp_code}. '
        f'It expires in {expiry_minutes} minutes. Do not share this code with anyone.'
    )
    html = (
        '<div style="font-family:Arial,sans-serif;max-width:480px;margin:0 auto;padding:24px;border:1px solid #e0dcd3;">'
        '<p style="font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;">ISRA MOBILES // ACCOUNT SIGN IN</p>'
        '<h2 style="margin:0 0 12px;color:#141615;">Your verification code</h2>'
        f'<p style="font-size:28px;font-weight:700;letter-spacing:6px;margin:16px 0;padding:14px 18px;background:#faf8f4;border:1px solid #c5bfb3;text-align:center;color:#141615;">{otp_code}</p>'
        f'<p style="font-size:13px;color:#525552;line-height:1.5;">Enter this 6-digit code to sign in to your ISRA MOBILES account. This code expires in {expiry_minutes} minutes.</p>'
        '<p style="font-size:12px;color:#6e706c;margin-top:20px;">If you did not request this login, you can safely ignore this email.</p>'
        '</div>'
    )
    return subject, text, html


class BaseEmailProvider:
    provider_name = 'base'

    def validate_configured(self) -> None:
        return None

    def send_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str = '',
        metadata=None,
    ) -> EmailSendResult:
        raise NotImplementedError

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> EmailSendResult:
        raise NotImplementedError


class ConsoleEmailProvider(BaseEmailProvider):
    """Development-only backend printing Email OTPs and transactional emails to the console."""

    provider_name = 'console'

    def validate_configured(self) -> None:
        if not settings.DEBUG:
            raise EmailProviderNotConfiguredError(
                'Console email delivery cannot be used when DEBUG is False.'
            )

    def send_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str = '',
        metadata=None,
    ) -> EmailSendResult:
        self.validate_configured()
        recipient = validate_recipient_email(to)
        clean_subject = _sanitize_header_text(subject) or 'ISRA MOBILES Notification'
        message = f'[ISRA MOBILES DEV EMAIL] To: {recipient} | Subject: {clean_subject}\n{text}'
        print(message, flush=True)
        logger.info('[ISRA MOBILES DEV EMAIL] To: %s | Subject: %s', recipient, clean_subject)
        return EmailSendResult(provider_name=self.provider_name, message_id='')

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> EmailSendResult:
        self.validate_configured()
        recipient = validate_recipient_email(email)
        message = (
            f'[ISRA MOBILES DEV EMAIL OTP] {recipient} -> {otp_code} '
            f'(expires in {expiry_minutes} minutes)'
        )
        print(message, flush=True)
        logger.info('Development OTP issued for %s (expires in %s minutes)', recipient, expiry_minutes)
        return EmailSendResult(provider_name=self.provider_name, message_id='')


class InMemoryEmailProvider(BaseEmailProvider):
    """Test-only backend capturing issued OTPs and transactional emails in memory."""

    provider_name = 'in_memory'
    outbox = []

    def send_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str = '',
        metadata=None,
    ) -> EmailSendResult:
        recipient = validate_recipient_email(to)
        clean_subject = _sanitize_header_text(subject) or 'ISRA MOBILES Notification'
        message_id = f'inmem-{uuid4().hex[:12]}'
        entry = {
            'to': recipient,
            'email': recipient,
            'subject': clean_subject,
            'text': str(text or ''),
            'html': str(html or ''),
            'message_id': message_id,
        }
        if isinstance(metadata, dict):
            entry.update(metadata)
        self.outbox.append(entry)
        return EmailSendResult(provider_name=self.provider_name, message_id=message_id)

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> EmailSendResult:
        subject, text, html = build_otp_email_content(otp_code, expiry_minutes)
        return self.send_email(
            to=email,
            subject=subject,
            text=text,
            html=html,
            metadata={
                'otp_code': otp_code,
                'expiry_minutes': expiry_minutes,
            },
        )


class UnconfiguredProductionEmailProvider(BaseEmailProvider):
    """Fail-safe guard used in production until an email provider is configured."""

    provider_name = 'unconfigured'

    def validate_configured(self) -> None:
        raise EmailProviderNotConfiguredError(
            'No production Email delivery backend is configured.'
        )

    def send_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str = '',
        metadata=None,
    ) -> EmailSendResult:
        raise EmailProviderNotConfiguredError(
            'No production Email delivery backend is configured.'
        )

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> EmailSendResult:
        raise EmailProviderNotConfiguredError(
            'No production Email OTP delivery backend is configured.'
        )


class BrevoEmailProvider(BaseEmailProvider):
    """
    Delivers transactional and OTP emails over HTTPS using Brevo Transactional Email API v3.
    Uses Python standard-library HTTP client with short configurable timeouts and strict
    distinction between permanent errors, transient errors, and unknown HTTP outcomes.
    """

    provider_name = 'brevo'
    API_URL = 'https://api.brevo.com/v3/smtp/email'

    def __init__(
        self,
        *,
        api_key='',
        sender_email='',
        sender_name='',
        reply_to_email='',
        timeout_seconds=None,
        api_url='',
    ):
        self.api_key = (
            api_key
            or getattr(settings, 'BREVO_API_KEY', '')
            or os.getenv('BREVO_API_KEY', '')
        ).strip().strip('"').strip("'").strip()
        self.sender_email = (
            sender_email
            or getattr(settings, 'BREVO_SENDER_EMAIL', '')
            or os.getenv('BREVO_SENDER_EMAIL', '')
        ).strip().strip('"').strip("'").strip()
        self.sender_name = _sanitize_header_text(
            sender_name
            or getattr(settings, 'BREVO_SENDER_NAME', '')
            or os.getenv('BREVO_SENDER_NAME', '')
            or 'ISRA MOBILES',
            max_length=120,
        ) or 'ISRA MOBILES'
        self.reply_to_email = (
            reply_to_email
            or getattr(settings, 'BREVO_REPLY_TO_EMAIL', '')
            or os.getenv('BREVO_REPLY_TO_EMAIL', '')
        ).strip()
        raw_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else getattr(settings, 'BREVO_API_TIMEOUT_SECONDS', 10)
        )
        try:
            self.timeout_seconds = max(1, int(raw_timeout))
        except (TypeError, ValueError):
            self.timeout_seconds = 10
        self.api_url = (api_url or self.API_URL).strip()

    def validate_configured(self) -> None:
        if not self.api_key:
            raise EmailProviderNotConfiguredError('Brevo API key is not configured.')
        if self.api_key.startswith('xsmtpsib-'):
            raise EmailProviderNotConfiguredError(
                'BREVO_API_KEY appears to be a Brevo SMTP password (xsmtpsib-...). '
                'Generate and configure a Brevo v3 API key (xkeysib-...) instead.'
            )
        if not self.sender_email:
            raise EmailProviderNotConfiguredError('Brevo sender email is not configured.')
        try:
            validate_recipient_email(self.sender_email, field_name='sender')
        except EmailProviderPermanentError as exc:
            raise EmailProviderNotConfiguredError('Brevo sender email is invalid.') from exc
        if self.reply_to_email:
            try:
                validate_recipient_email(self.reply_to_email, field_name='reply-to')
            except EmailProviderPermanentError as exc:
                raise EmailProviderNotConfiguredError('Brevo reply-to email is invalid.') from exc

    def _safe_error_message(self, raw_body: str, status_code: int) -> str:
        redacted = _redact_secrets(raw_body, (self.api_key,))
        try:
            parsed = json.loads(redacted)
            if isinstance(parsed, dict):
                detail = _sanitize_header_text(
                    parsed.get('message') or parsed.get('code') or '',
                    max_length=180,
                )
                if detail:
                    return _redact_secrets(detail, (self.api_key,))
        except (TypeError, ValueError):
            pass
        plain = _sanitize_header_text(redacted, max_length=180)
        if plain and not plain.startswith('<'):
            return plain
        return f'HTTP {status_code}'

    def _classify_http_error(self, status_code: int, raw_body: str) -> EmailDeliveryError:
        detail = self._safe_error_message(raw_body, status_code)
        if status_code in (401, 403):
            logger.error('Brevo API authentication rejected (HTTP %s): %s', status_code, detail)
            return EmailProviderPermanentError(
                'Email provider authentication failed.',
                status_code=status_code,
                provider_name=self.provider_name,
                is_retryable=False,
            )
        if status_code in (400, 404, 422):
            logger.error('Brevo API rejected request (HTTP %s): %s', status_code, detail)
            return EmailProviderPermanentError(
                f'Email provider rejected request: {detail}',
                status_code=status_code,
                provider_name=self.provider_name,
                is_retryable=False,
            )
        if status_code == 402:
            logger.error('Brevo API quota or credit limit reached (HTTP 402)')
            return EmailProviderTransientError(
                'Email provider quota exceeded.',
                status_code=402,
                provider_name=self.provider_name,
                is_retryable=True,
            )
        if status_code == 429:
            logger.warning('Brevo API rate limit reached (HTTP 429)')
            return EmailProviderTransientError(
                'Email provider rate limit exceeded.',
                status_code=429,
                provider_name=self.provider_name,
                is_retryable=True,
            )
        logger.error('Brevo API upstream error (HTTP %s): %s', status_code, detail)
        return EmailProviderTransientError(
            f'Email provider temporary failure (HTTP {status_code}).',
            status_code=status_code,
            provider_name=self.provider_name,
            is_retryable=True,
        )

    def _post_brevo_email(self, payload: dict) -> EmailSendResult:
        self.validate_configured()

        request_obj = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'api-key': self.api_key,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'User-Agent': 'Mozilla/5.0 (compatible; ISRA-MOBILES-Backend/1.0)',
            },
            method='POST',
        )

        try:
            with urllib.request.urlopen(request_obj, timeout=self.timeout_seconds) as response:
                status_code = getattr(response, 'status', 201)
                raw_body = response.read().decode('utf-8', errors='replace')
        except urllib.error.HTTPError as exc:
            error_body = ''
            try:
                error_body = exc.read().decode('utf-8', errors='replace')
            except Exception:
                error_body = ''
            raise self._classify_http_error(exc.code, error_body) from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, 'reason', None)
            if isinstance(reason, (TimeoutError, socket.timeout)) or 'timed out' in str(reason or exc).lower():
                logger.warning('Brevo API request timed out; delivery outcome unknown.')
                raise EmailProviderUncertainOutcomeError(
                    'Email provider request timed out; acceptance status is unknown.',
                    provider_name=self.provider_name,
                ) from None
            safe_reason = _redact_secrets(str(reason or exc), (self.api_key,))
            logger.error('Brevo API connection error: %s', safe_reason)
            raise EmailProviderTransientError(
                'Unable to reach email delivery service.',
                provider_name=self.provider_name,
                is_retryable=True,
            ) from None
        except (TimeoutError, socket.timeout, http.client.HTTPException) as exc:
            logger.warning('Brevo API transport interruption; delivery outcome unknown: %s', type(exc).__name__)
            raise EmailProviderUncertainOutcomeError(
                'Email provider connection was interrupted; acceptance status is unknown.',
                provider_name=self.provider_name,
            ) from None
        except OSError as exc:
            safe_exc = _redact_secrets(str(exc), (self.api_key,))
            logger.error('Brevo API OS transport failure: %s', safe_exc)
            raise EmailProviderTransientError(
                'Unable to reach email delivery service.',
                provider_name=self.provider_name,
                is_retryable=True,
            ) from None

        if status_code >= 400:
            raise self._classify_http_error(status_code, raw_body)

        try:
            parsed = json.loads(raw_body)
        except (TypeError, ValueError):
            logger.error('Brevo API returned malformed JSON on HTTP %s.', status_code)
            raise EmailProviderUncertainOutcomeError(
                'Email provider returned an unreadable acceptance response.',
                status_code=status_code,
                provider_name=self.provider_name,
            ) from None

        message_id = str(parsed.get('messageId') or '').strip() if isinstance(parsed, dict) else ''
        if not message_id:
            logger.error('Brevo API HTTP %s missing messageId in response.', status_code)
            raise EmailProviderUncertainOutcomeError(
                'Email provider acceptance response did not include a message ID.',
                status_code=status_code,
                provider_name=self.provider_name,
            )

        return EmailSendResult(
            provider_name=self.provider_name,
            message_id=message_id[:255],
            accepted=True,
        )

    def send_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str = '',
        metadata=None,
    ) -> EmailSendResult:
        recipient = validate_recipient_email(to)
        clean_subject = _sanitize_header_text(subject)
        if not clean_subject:
            raise EmailProviderPermanentError('Email subject cannot be empty.')
        text_body = str(text or '')
        html_body = str(html or '')
        if not text_body.strip() and not html_body.strip():
            raise EmailProviderPermanentError('Email body cannot be empty.')

        payload = {
            'sender': {
                'name': self.sender_name,
                'email': self.sender_email,
            },
            'to': [{'email': recipient}],
            'subject': clean_subject,
        }
        if self.reply_to_email:
            payload['replyTo'] = {'email': self.reply_to_email}
        if text_body:
            payload['textContent'] = text_body
        if html_body:
            payload['htmlContent'] = html_body

        return self._post_brevo_email(payload)

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> EmailSendResult:
        subject, text, html = build_otp_email_content(otp_code, expiry_minutes)
        return self.send_email(
            to=email,
            subject=subject,
            text=text,
            html=html,
        )


class GoogleAppsScriptEmailProvider(BaseEmailProvider):
    """
    Delivers OTP and transactional emails over HTTPS port 443 via a user-owned Google Apps Script
    Web App using Gmail (`MailApp.sendEmail`) without SMTP ports or paid providers.
    Preserved as fallback during transition to Brevo.
    """

    provider_name = 'apps_script'

    def __init__(self, webhook_url='', secret='', timeout_seconds=12):
        self.webhook_url = (
            webhook_url
            or getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_URL', '')
            or os.getenv('GOOGLE_APPS_SCRIPT_OTP_URL', '')
        ).strip()
        self.secret = (
            secret
            or getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
            or os.getenv('GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
        ).strip()
        self.timeout_seconds = timeout_seconds

    def validate_configured(self) -> None:
        if not self.webhook_url or not self.secret:
            raise EmailProviderNotConfiguredError(
                'Google Apps Script webhook URL or secret is not configured.'
            )

    def _post_json(self, payload: dict) -> EmailSendResult:
        self.validate_configured()

        request_obj = urllib.request.Request(
            self.webhook_url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )

        try:
            with urllib.request.urlopen(request_obj, timeout=self.timeout_seconds) as response:
                status_code = getattr(response, 'status', 200)
                raw_body = response.read().decode('utf-8', errors='replace')
        except (TimeoutError, socket.timeout, http.client.HTTPException):
            logger.warning('Apps Script email webhook timed out or connection interrupted.')
            raise EmailProviderUncertainOutcomeError(
                'Unable to confirm email delivery with Google Apps Script.',
                provider_name=self.provider_name,
            ) from None
        except urllib.error.HTTPError as exc:
            logger.error('Apps Script email webhook returned HTTP %s', exc.code)
            raise EmailProviderTransientError(
                'Email delivery service rejected the request.',
                status_code=exc.code,
                provider_name=self.provider_name,
                is_retryable=exc.code >= 500 or exc.code == 429,
            ) from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, 'reason', None)
            if isinstance(reason, (TimeoutError, socket.timeout)) or 'timed out' in str(reason or exc).lower():
                logger.warning('Apps Script email webhook timed out.')
                raise EmailProviderUncertainOutcomeError(
                    'Unable to confirm email delivery with Google Apps Script.',
                    provider_name=self.provider_name,
                ) from None
            safe_exc = _redact_secrets(str(reason or exc), (self.secret, self.webhook_url))
            logger.error('Apps Script email webhook network failure: %s', safe_exc)
            raise EmailProviderTransientError(
                'Unable to reach email delivery service.',
                provider_name=self.provider_name,
            ) from None
        except OSError as exc:
            safe_exc = _redact_secrets(str(exc), (self.secret, self.webhook_url))
            logger.error('Apps Script email webhook OS failure: %s', safe_exc)
            raise EmailProviderTransientError(
                'Unable to reach email delivery service.',
                provider_name=self.provider_name,
            ) from None

        if status_code >= 400:
            logger.error('Apps Script email webhook returned HTTP %s', status_code)
            raise EmailProviderTransientError(
                'Email delivery service rejected the request.',
                status_code=status_code,
                provider_name=self.provider_name,
            )

        try:
            parsed = json.loads(raw_body)
        except (TypeError, ValueError):
            logger.error('Apps Script email webhook returned invalid JSON.')
            raise EmailProviderUncertainOutcomeError(
                'Unexpected response from email delivery service.',
                status_code=status_code,
                provider_name=self.provider_name,
            ) from None

        if not isinstance(parsed, dict) or parsed.get('status') != 'success':
            err_msg = _redact_secrets(
                (parsed or {}).get('message') if isinstance(parsed, dict) else 'Delivery failed',
                (self.secret,),
            )
            logger.error('Apps Script email webhook failed: %s', err_msg)
            raise EmailProviderTransientError(
                'Email delivery service could not send the message.',
                provider_name=self.provider_name,
            )

        message_id = str(parsed.get('messageId') or parsed.get('message_id') or '').strip()
        return EmailSendResult(
            provider_name=self.provider_name,
            message_id=message_id[:255],
            accepted=True,
        )

    def send_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        html: str = '',
        metadata=None,
    ) -> EmailSendResult:
        recipient = validate_recipient_email(to)
        clean_subject = _sanitize_header_text(subject) or 'ISRA MOBILES Notification'
        payload = {
            'secret': self.secret,
            'to': recipient,
            'subject': clean_subject,
            'text': str(text or ''),
        }
        if html:
            payload['html'] = str(html)
        return self._post_json(payload)

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> EmailSendResult:
        recipient = validate_recipient_email(email)
        subject, text, html = build_otp_email_content(otp_code, expiry_minutes)
        payload = {
            'secret': self.secret,
            'to': recipient,
            'subject': subject,
            'otp': otp_code,
            'expiry_minutes': expiry_minutes,
            'text': text,
            'html': html,
        }
        return self._post_json(payload)


def get_email_provider() -> BaseEmailProvider:
    """
    Central factory selecting the configured transactional/OTP email provider.
    Never silently falls back from an explicitly configured backend (e.g. Brevo)
    to another backend so duplicate emails cannot be emitted on errors.
    """
    backend_setting = (
        getattr(settings, 'EMAIL_DELIVERY_BACKEND', '')
        or os.getenv('EMAIL_DELIVERY_BACKEND', '')
        or getattr(settings, 'EMAIL_OTP_DELIVERY_BACKEND', '')
        or os.getenv('EMAIL_OTP_DELIVERY_BACKEND', '')
        or getattr(settings, 'OTP_DELIVERY_BACKEND', '')
        or os.getenv('OTP_DELIVERY_BACKEND', '')
    )
    backend = str(backend_setting or '').strip()

    apps_script_url = (
        getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_URL', '')
        or os.getenv('GOOGLE_APPS_SCRIPT_OTP_URL', '')
    ).strip()
    apps_script_secret = (
        getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
        or os.getenv('GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
    ).strip()

    if not backend:
        if apps_script_url and apps_script_secret:
            return GoogleAppsScriptEmailProvider(
                webhook_url=apps_script_url,
                secret=apps_script_secret,
            )
        if settings.DEBUG:
            return ConsoleEmailProvider()
        return UnconfiguredProductionEmailProvider()

    normalized = backend.lower()
    if normalized == 'brevo':
        return BrevoEmailProvider()

    if normalized == 'console':
        if not settings.DEBUG:
            raise EmailProviderNotConfiguredError(
                'Console email delivery is disabled in production (DEBUG=False).'
            )
        return ConsoleEmailProvider()

    if normalized == 'in_memory':
        return InMemoryEmailProvider()

    if normalized == 'unconfigured':
        return UnconfiguredProductionEmailProvider()

    if normalized == 'apps_script':
        return GoogleAppsScriptEmailProvider(
            webhook_url=apps_script_url,
            secret=apps_script_secret,
        )

    try:
        provider_cls = import_string(backend)
    except ImportError as exc:
        raise EmailProviderNotConfiguredError(
            f'Configured Email provider "{backend}" could not be imported.'
        ) from exc

    if not isinstance(provider_cls, type) or not issubclass(provider_cls, BaseEmailProvider):
        raise EmailProviderNotConfiguredError(
            f'Configured Email provider "{backend}" must inherit from BaseEmailProvider.'
        )

    return provider_cls()
