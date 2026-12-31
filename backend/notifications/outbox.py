from datetime import timedelta
import logging
import os

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .email_providers import (
    EmailDeliveryError,
    EmailProviderNotConfiguredError,
    EmailProviderPermanentError,
    EmailProviderUncertainOutcomeError,
    _redact_secrets,
    get_email_provider,
)
from .models import EmailOutbox

logger = logging.getLogger(__name__)

STALE_SENDING_LOCK_MINUTES = 5
MAX_EMAIL_RETRY_ATTEMPTS = 5
MAX_BACKOFF_MINUTES = 60


def get_stale_sending_cutoff(*, now=None, lock_minutes=None):
    """Return cutoff timestamp so active sends within provider timeout are not reclaimed."""
    current = now or timezone.now()
    minutes = STALE_SENDING_LOCK_MINUTES if lock_minutes is None else max(1, int(lock_minutes))
    try:
        brevo_timeout = max(0, int(getattr(settings, 'BREVO_API_TIMEOUT_SECONDS', 10) or 0))
    except (TypeError, ValueError):
        brevo_timeout = 10
    try:
        apps_timeout = max(0, int(getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_TIMEOUT_SECONDS', 10) or 0))
    except (TypeError, ValueError):
        apps_timeout = 10
    min_seconds = max(minutes * 60, max(brevo_timeout, apps_timeout) + 60)
    return current - timedelta(seconds=min_seconds)

_INELIGIBLE_TERMINAL_STATUSES = (
    EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
    EmailOutbox.Status.DELIVERED,
)


def _active_redaction_secrets():
    return (
        getattr(settings, 'BREVO_API_KEY', '') or os.getenv('BREVO_API_KEY', ''),
        getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_SECRET', '') or os.getenv('GOOGLE_APPS_SCRIPT_OTP_SECRET', ''),
        getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_URL', '') or os.getenv('GOOGLE_APPS_SCRIPT_OTP_URL', ''),
    )


def _compute_next_retry_at(attempt_count: int, now):
    if attempt_count >= MAX_EMAIL_RETRY_ATTEMPTS:
        return None
    delay_minutes = min(MAX_BACKOFF_MINUTES, 2 ** max(0, attempt_count - 1))
    return now + timedelta(minutes=delay_minutes)


def _sync_repair_log(
    repair_log,
    *,
    status: str,
    subject: str = '',
    recipient_email: str = '',
    failure_reason: str = '',
    now=None,
    increment_attempt=False,
):
    if repair_log is None:
        return
    repair_log.status = status
    if subject:
        repair_log.subject = str(subject)[:255]
    if recipient_email:
        repair_log.recipient_email = recipient_email
    if increment_attempt:
        repair_log.attempt_count += 1
        repair_log.last_attempt_at = now or timezone.now()
    repair_log.last_error = str(failure_reason or '')[:400]
    update_fields = ['status', 'last_error', 'updated_at']
    if subject:
        update_fields.append('subject')
    if recipient_email:
        update_fields.append('recipient_email')
    if increment_attempt:
        update_fields.extend(['attempt_count', 'last_attempt_at'])
    if status == 'sent' and not repair_log.sent_at:
        repair_log.sent_at = now or timezone.now()
        update_fields.append('sent_at')
    repair_log.save(update_fields=update_fields)


def _render_outbox_message(entry: EmailOutbox) -> tuple[str, str, str]:
    if entry.source_app in (EmailOutbox.SourceApp.ORDERS, EmailOutbox.SourceApp.PAYMENTS):
        from orders.emails import render_order_outbox_email

        return render_order_outbox_email(entry)
    if entry.source_app == EmailOutbox.SourceApp.REPAIRS:
        from repairs.notifications import render_repair_outbox_email

        return render_repair_outbox_email(entry)
    raise EmailProviderPermanentError(
        f'Unsupported outbox source app "{entry.source_app}".'
    )


def queue_email_outbox_event(
    *,
    idempotency_key: str,
    source_app: str,
    source_entity_id: str,
    event_type: str,
    audience: str,
    recipient_email: str,
    customer=None,
    order=None,
    repair_appointment=None,
    repair_log=None,
    subject: str = '',
    context_data=None,
):
    """
    Create or retrieve an idempotent EmailOutbox entry inside the caller's transaction.
    Sanitizes caller context and never emits HTTP calls inside DB transactions.
    """
    clean_recipient = str(recipient_email or '').strip().lower()
    clean_key = str(idempotency_key or '').strip()[:180]
    safe_context = context_data if isinstance(context_data, dict) else {}

    defaults = {
        'customer': customer,
        'order': order,
        'repair_appointment': repair_appointment,
        'repair_log': repair_log,
        'audience': audience,
        'source_app': source_app,
        'source_entity_id': str(source_entity_id)[:80],
        'event_type': str(event_type)[:64],
        'recipient_email': clean_recipient,
        'subject': str(subject or '')[:255],
        'context_data': safe_context,
        'status': EmailOutbox.Status.PENDING,
    }

    try:
        with transaction.atomic():
            entry, created = EmailOutbox.objects.get_or_create(
                idempotency_key=clean_key,
                defaults=defaults,
            )
            return entry, created
    except IntegrityError:
        existing = EmailOutbox.objects.filter(
            Q(idempotency_key=clean_key)
            | Q(
                source_app=source_app,
                source_entity_id=str(source_entity_id)[:80],
                event_type=str(event_type)[:64],
                audience=audience,
                recipient_email=clean_recipient,
            )
        ).first()
        if existing is not None:
            return existing, False
        raise


def dispatch_email_outbox_entry(
    entry_id: int,
    *,
    allow_retry_failed: bool = False,
    allow_retry_unknown: bool = False,
    ignore_backoff: bool = False,
    provider_resolver=None,
):
    """
    Claim one EmailOutbox row in a short transaction, execute provider HTTP delivery
    strictly outside open DB transactions, and record the resulting delivery state.
    """
    now = timezone.now()
    stale_cutoff = get_stale_sending_cutoff(now=now)

    claimed = False
    rendered_payload = None
    render_error = None

    with transaction.atomic():
        entry = (
            EmailOutbox.objects
            .select_for_update()
            .filter(pk=entry_id)
            .first()
        )
        if entry is None:
            return None

        if entry.status in _INELIGIBLE_TERMINAL_STATUSES:
            return entry

        if entry.status == EmailOutbox.Status.UNKNOWN and not allow_retry_unknown:
            return entry

        if entry.status == EmailOutbox.Status.FAILED:
            if not allow_retry_failed:
                return entry
            if not ignore_backoff:
                if entry.attempt_count >= MAX_EMAIL_RETRY_ATTEMPTS:
                    return entry
                if entry.next_retry_at is None or entry.next_retry_at > now:
                    return entry

        if entry.status == EmailOutbox.Status.SENDING:
            if entry.last_attempt_at and entry.last_attempt_at > stale_cutoff:
                return entry

        entry.status = EmailOutbox.Status.SENDING
        entry.attempt_count += 1
        entry.last_attempt_at = now
        entry.next_retry_at = None
        entry.failure_reason = ''

        try:
            subject, text, html = _render_outbox_message(entry)
            rendered_payload = (subject, text, html)
            entry.subject = str(subject or '')[:255]
        except Exception as exc:
            render_error = exc

        entry.save(
            update_fields=[
                'status',
                'attempt_count',
                'last_attempt_at',
                'next_retry_at',
                'failure_reason',
                'subject',
                'updated_at',
            ]
        )
        _sync_repair_log(
            entry.repair_log,
            status='sending',
            subject=entry.subject,
            failure_reason='',
            now=now,
            increment_attempt=True,
        )
        claimed = True

    if not claimed:
        return None

    provider = None
    send_result = None
    delivery_exc = render_error

    if delivery_exc is None:
        subject, text, html = rendered_payload
        resolver = provider_resolver or get_email_provider
        try:
            provider = resolver()
            send_result = provider.send_email(
                to=entry.recipient_email,
                subject=subject,
                text=text,
                html=html,
                metadata={
                    'source_app': entry.source_app,
                    'source_entity_id': entry.source_entity_id,
                    'event_type': entry.event_type,
                    'audience': entry.audience,
                    'outbox_id': entry.id,
                },
            )
        except Exception as exc:
            delivery_exc = exc

    finish_now = timezone.now()
    provider_name = (
        getattr(send_result, 'provider_name', '')
        or getattr(delivery_exc, 'provider_name', '')
        or getattr(provider, 'provider_name', '')
    )[:40]

    with transaction.atomic():
        locked = (
            EmailOutbox.objects
            .select_for_update()
            .get(pk=entry_id)
        )

        if delivery_exc is None and send_result is not None:
            if locked.status != EmailOutbox.Status.DELIVERED:
                locked.status = EmailOutbox.Status.ACCEPTED_BY_PROVIDER
            locked.provider_name = provider_name or locked.provider_name
            locked.provider_message_id = str(send_result.message_id or '')[:255]
            if locked.provider_accepted_at is None:
                locked.provider_accepted_at = finish_now
            locked.next_retry_at = None
            locked.failure_reason = ''
            locked.save(
                update_fields=[
                    'status',
                    'provider_name',
                    'provider_message_id',
                    'provider_accepted_at',
                    'next_retry_at',
                    'failure_reason',
                    'updated_at',
                ]
            )
            _sync_repair_log(
                locked.repair_log,
                status='sent',
                subject=locked.subject,
                recipient_email=locked.recipient_email,
                failure_reason='',
                now=finish_now,
            )
            return locked

        redacted_reason = _redact_secrets(str(delivery_exc), _active_redaction_secrets())[:1000]
        locked.provider_name = provider_name or locked.provider_name

        if isinstance(delivery_exc, EmailProviderUncertainOutcomeError):
            locked.status = EmailOutbox.Status.UNKNOWN
            locked.next_retry_at = None
            locked.failure_reason = redacted_reason
            logger.warning(
                'EmailOutbox %s moved to UNKNOWN (%s): %s',
                locked.id,
                locked.event_type,
                redacted_reason,
            )
        elif isinstance(delivery_exc, (EmailProviderPermanentError, EmailProviderNotConfiguredError)):
            locked.status = EmailOutbox.Status.FAILED
            locked.next_retry_at = None
            locked.failure_reason = redacted_reason
            logger.error(
                'EmailOutbox %s permanent/unconfigured failure (%s): %s',
                locked.id,
                locked.event_type,
                redacted_reason,
            )
        elif isinstance(delivery_exc, EmailDeliveryError) or isinstance(delivery_exc, Exception):
            locked.status = EmailOutbox.Status.FAILED
            locked.next_retry_at = _compute_next_retry_at(locked.attempt_count, finish_now)
            locked.failure_reason = redacted_reason or type(delivery_exc).__name__
            logger.error(
                'EmailOutbox %s transient/delivery failure (%s): %s',
                locked.id,
                locked.event_type,
                locked.failure_reason,
            )

        locked.save(
            update_fields=[
                'status',
                'provider_name',
                'next_retry_at',
                'failure_reason',
                'updated_at',
            ]
        )
        _sync_repair_log(
            locked.repair_log,
            status='failed',
            subject=locked.subject,
            failure_reason=locked.failure_reason,
            now=finish_now,
        )
        return locked


def dispatch_email_outbox_entries(entry_ids, *, provider_resolver=None):
    results = []
    for entry_id in entry_ids:
        results.append(
            dispatch_email_outbox_entry(
                entry_id,
                provider_resolver=provider_resolver,
            )
        )
    return results


def retry_eligible_email_outbox_entries(*, limit: int = 50, ignore_backoff: bool = False):
    now = timezone.now()
    stale_cutoff = get_stale_sending_cutoff(now=now)

    failed_filter = Q(
        status=EmailOutbox.Status.FAILED,
        attempt_count__lt=MAX_EMAIL_RETRY_ATTEMPTS,
    )
    if ignore_backoff:
        failed_filter &= Q(next_retry_at__isnull=False)
    else:
        failed_filter &= Q(next_retry_at__isnull=False, next_retry_at__lte=now)

    stale_sending_filter = Q(
        status=EmailOutbox.Status.SENDING,
    ) & (Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lte=stale_cutoff))

    pending_filter = Q(status=EmailOutbox.Status.PENDING)

    candidate_ids = list(
        EmailOutbox.objects
        .filter(failed_filter | stale_sending_filter | pending_filter)
        .order_by('created_at', 'id')
        .values_list('id', flat=True)[:limit]
    )

    stats = {
        'checked': len(candidate_ids),
        'accepted': 0,
        'failed': 0,
        'unknown': 0,
        'skipped': 0,
    }

    for entry_id in candidate_ids:
        result = dispatch_email_outbox_entry(
            entry_id,
            allow_retry_failed=True,
            ignore_backoff=ignore_backoff,
        )
        if result is None:
            stats['skipped'] += 1
        elif result.status in _INELIGIBLE_TERMINAL_STATUSES:
            stats['accepted'] += 1
        elif result.status == EmailOutbox.Status.UNKNOWN:
            stats['unknown'] += 1
        else:
            stats['failed'] += 1

    return stats
