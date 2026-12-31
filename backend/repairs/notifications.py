from datetime import timedelta
from decimal import Decimal
import html
import logging
import os
import re
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from customers.email_otp import EmailDeliveryError, get_email_otp_provider
from notifications.email_providers import EmailProviderPermanentError
from notifications.models import EmailOutbox
from notifications.outbox import (
    MAX_EMAIL_RETRY_ATTEMPTS,
    dispatch_email_outbox_entry,
    queue_email_outbox_event,
)
from .models import RepairAppointment, RepairNotificationLog

logger = logging.getLogger(__name__)

STALE_SENDING_LOCK_MINUTES = 5

STATUS_TO_NOTIFICATION_EVENT = {
    RepairAppointment.AppointmentStatus.CONFIRMED: (
        RepairNotificationLog.EventType.STATUS_CONFIRMED
    ),
    RepairAppointment.AppointmentStatus.COMPLETED: (
        RepairNotificationLog.EventType.STATUS_COMPLETED
    ),
    RepairAppointment.AppointmentStatus.CANCELLED: (
        RepairNotificationLog.EventType.STATUS_CANCELLED
    ),
    RepairAppointment.AppointmentStatus.NO_SHOW: (
        RepairNotificationLog.EventType.STATUS_NO_SHOW
    ),
}


def _parse_email_list(raw_value):
    candidates = re.split(r'[,;]+', str(raw_value or ''))
    emails = []
    seen = set()
    for candidate in candidates:
        cleaned = candidate.strip()
        lowered = cleaned.lower()
        if not cleaned or lowered in seen:
            continue
        try:
            validate_email(cleaned)
        except DjangoValidationError:
            continue
        seen.add(lowered)
        emails.append(lowered)
    return emails


def get_repair_staff_emails():
    """
    Resolve configured staff email recipients without hardcoding addresses.

    Prefers `REPAIR_STAFF_EMAIL` when set, otherwise falls back to existing
    `SHOP_OWNER_EMAIL` configuration.
    """
    repair_specific = (
        getattr(settings, 'REPAIR_STAFF_EMAIL', '')
        or os.getenv('REPAIR_STAFF_EMAIL', '')
    )
    specific_emails = _parse_email_list(repair_specific)
    if specific_emails:
        return specific_emails

    shop_owner = (
        getattr(settings, 'SHOP_OWNER_EMAIL', '')
        or os.getenv('SHOP_OWNER_EMAIL', '')
    )
    return _parse_email_list(shop_owner)


def get_verified_customer_email(appointment):
    """
    Return the verified email address for an active customer account.

    Never reads unverified inputs, ignores unverified Customer emails,
    and never falls back to `user.email`.
    """
    customer = getattr(appointment, 'customer', None)
    if customer is None or not getattr(customer, 'is_active', False):
        return ''
    user = getattr(customer, 'user', None)
    if user is None or not getattr(user, 'is_active', False):
        return ''

    cleaned = customer.get_verified_email()
    if not cleaned:
        return ''
    try:
        validate_email(cleaned)
    except DjangoValidationError:
        return ''
    return cleaned


def _format_inr(amount):
    quantized = Decimal(amount).quantize(Decimal('0.01'))
    if quantized == quantized.to_integral_value():
        return f'{int(quantized):,}'
    return f'{quantized:,.2f}'


def _format_pricing_snapshot_text(appointment):
    price_type = appointment.price_type
    quoted = appointment.quoted_price
    if price_type == RepairAppointment.AppointmentPriceType.FIXED and quoted is not None:
        return f'Fixed Price: Rs. {_format_inr(quoted)}'
    if price_type == RepairAppointment.AppointmentPriceType.STARTING_FROM and quoted is not None:
        return f'Starting from Rs. {_format_inr(quoted)}'
    if price_type == RepairAppointment.AppointmentPriceType.INSPECTION_REQUIRED:
        return 'Inspection required (final quote confirmed after physical inspection)'
    return 'Price to be confirmed at ISRA MOBILES repair desk'


def _format_pricing_disclaimer(price_type):
    if price_type == RepairAppointment.AppointmentPriceType.FIXED:
        return (
            'This appointment is for an in-store visit at ISRA MOBILES. The saved fixed price '
            'applies to the selected repair service unless physical inspection identifies '
            'additional faults that you approve beforehand.'
        )
    if price_type == RepairAppointment.AppointmentPriceType.STARTING_FROM:
        return (
            'This appointment is for an in-store visit at ISRA MOBILES. Starting prices are '
            'estimates only and are not guaranteed final repair costs; final repair pricing may '
            'be confirmed after physical inspection at our repair desk.'
        )
    return (
        'This appointment is for an in-store visit at ISRA MOBILES. Inspection-based repair '
        'services do not carry a fixed online quote; final repair pricing will be confirmed after '
        'physical inspection at our repair desk.'
    )


def _format_schedule_date_and_slot(appointment):
    date_label = appointment.appointment_date.strftime('%a, %d %b %Y')
    time_label = (
        f'{appointment.start_time.strftime("%I:%M %p")} - '
        f'{appointment.end_time.strftime("%I:%M %p")} (Asia/Kolkata IST)'
    )
    return date_label, time_label


def _build_store_visit_rows():
    location = (getattr(settings, 'STORE_PICKUP_LOCATION', '') or '').strip()
    map_url = (getattr(settings, 'STORE_PICKUP_MAP_URL', '') or '').strip()
    rows = [
        (
            'Visit Location',
            location or 'In-store visit at ISRA MOBILES Repair Desk',
        )
    ]
    if map_url:
        rows.append(('Store Directions (Google Maps)', map_url))
    return rows


def _render_email_html(*, eyebrow, heading, intro, detail_rows, note_box='', footer_text=''):
    safe_eyebrow = html.escape(eyebrow)
    safe_heading = html.escape(heading)
    safe_intro = html.escape(intro)

    def _format_value(val):
        raw = str(val or '')
        if raw.startswith('https://') or raw.startswith('http://'):
            safe_url = html.escape(raw, quote=True)
            return (
                f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
                'style="color:#0F5C4D;text-decoration:underline;">'
                'Open Store Location in Google Maps &#8599;</a>'
            )
        return html.escape(raw)

    rows_html = ''.join(
        '<tr>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;color:#525552;font-size:13px;width:40%;">{html.escape(label)}</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;color:#141615;font-size:13px;font-weight:600;">{_format_value(value)}</td>'
        '</tr>'
        for label, value in detail_rows
    )

    note_html = ''
    if note_box:
        note_html = (
            '<div style="padding:12px 14px;background:#f2efe9;border:1px solid #e0dcd3;'
            f'font-size:12px;color:#525552;line-height:1.5;margin-bottom:16px;">{html.escape(note_box)}</div>'
        )

    footer_html = (
        f'<p style="font-size:12px;color:#6e706c;margin:14px 0 0;">{html.escape(footer_text)}</p>'
        if footer_text
        else ''
    )

    return (
        '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;padding:24px;background:#ffffff;border:1px solid #e0dcd3;">'
        f'<p style="font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;">{safe_eyebrow}</p>'
        f'<h2 style="margin:0 0 10px;color:#141615;">{safe_heading}</h2>'
        f'<p style="font-size:14px;color:#525552;line-height:1.55;margin:0 0 18px;">{safe_intro}</p>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:18px;background:#faf8f4;border:1px solid #e0dcd3;">'
        f'{rows_html}'
        '</table>'
        f'{note_html}'
        f'{footer_html}'
        '</div>'
    )


def _render_email_text(*, heading, intro, detail_rows, note_box='', footer_text=''):
    lines = [
        heading,
        '=' * len(heading),
        intro,
        '',
        *[f'{label}: {value}' for label, value in detail_rows],
    ]
    if note_box:
        lines.extend(['', note_box])
    if footer_text:
        lines.extend(['', footer_text])
    return '\n'.join(lines)


def _get_customer_display_name(customer):
    user = getattr(customer, 'user', None)
    if user is not None:
        full_name = (user.get_full_name() or '').strip()
        if full_name:
            return full_name
    return ''


def build_customer_repair_email(appointment, *, event_type, context_flags=None):
    """
    Build customer-facing plain-text and HTML repair appointment email.

    Strictly omits internal `admin_notes`, customer issue descriptions, OTPs, and credentials.
    """
    flags = context_flags if isinstance(context_flags, dict) else {}
    device_label = f'{appointment.brand_name_snapshot} {appointment.device_model_name_snapshot}'.strip()
    date_label, time_label = _format_schedule_date_and_slot(appointment)
    pricing_text = _format_pricing_snapshot_text(appointment)
    disclaimer = _format_pricing_disclaimer(appointment.price_type)

    base_rows = [
        ('Appointment Reference', appointment.reference_number),
        ('Current Status', appointment.get_status_display()),
        ('Device Brand & Model', device_label),
        ('Repair Service', appointment.repair_category_name_snapshot),
        ('Appointment Date', date_label),
        ('Appointment Time', time_label),
        ('Saved Pricing Snapshot', pricing_text),
    ]
    if (appointment.pricing_description or '').strip():
        base_rows.append(('Pricing Notes', appointment.pricing_description.strip()))
    base_rows.extend(_build_store_visit_rows())

    if event_type == RepairNotificationLog.EventType.BOOKING_CREATED:
        subject = f'ISRA MOBILES — Repair Appointment Received ({appointment.reference_number})'
        heading = 'Your in-store repair appointment is scheduled.'
        intro = (
            f'Thank you for booking with ISRA MOBILES. Please carry your device and reference number '
            f'{appointment.reference_number} when visiting our repair desk.'
        )
        eyebrow = 'ISRA MOBILES // REPAIR BOOKING'
        note_box = disclaimer
        footer_text = 'You can review or manage this appointment anytime under My Repair Appointments on ISRA MOBILES.'
    elif event_type == RepairNotificationLog.EventType.STATUS_CONFIRMED:
        subject = f'ISRA MOBILES — Repair Appointment Confirmed ({appointment.reference_number})'
        heading = 'Your repair appointment slot is confirmed.'
        intro = (
            f'Our repair team has confirmed appointment {appointment.reference_number}. '
            'Please visit ISRA MOBILES at your scheduled date and time.'
        )
        eyebrow = 'ISRA MOBILES // APPOINTMENT CONFIRMED'
        note_box = disclaimer
        footer_text = 'Bring your device and reference number to our repair desk.'
    elif event_type == RepairNotificationLog.EventType.STATUS_COMPLETED:
        subject = f'ISRA MOBILES — Repair Completed ({appointment.reference_number})'
        heading = 'Your repair service is completed.'
        intro = (
            f'Work on appointment {appointment.reference_number} for your {device_label} has been marked as completed. '
            'Thank you for choosing ISRA MOBILES.'
        )
        eyebrow = 'ISRA MOBILES // REPAIR COMPLETED'
        note_box = disclaimer
        footer_text = 'View full details anytime in My Repair Appointments.'
    elif event_type == RepairNotificationLog.EventType.STATUS_CANCELLED:
        initiated_by = flags.get('initiated_by', 'staff')
        if initiated_by == 'customer':
            subject = f'ISRA MOBILES — Cancellation Confirmed ({appointment.reference_number})'
            heading = 'Your repair appointment has been cancelled.'
            intro = (
                f'As requested, appointment {appointment.reference_number} has been cancelled and the reserved time slot has been released.'
            )
        else:
            subject = f'ISRA MOBILES — Repair Appointment Cancelled ({appointment.reference_number})'
            heading = 'Your repair appointment has been cancelled.'
            intro = (
                f'Appointment {appointment.reference_number} has been cancelled by the ISRA MOBILES team. '
                'You may book another available slot anytime on ISRA MOBILES.'
            )
        if (appointment.cancellation_reason or '').strip():
            base_rows.append(('Cancellation Reason', appointment.cancellation_reason.strip()))
        eyebrow = 'ISRA MOBILES // APPOINTMENT CANCELLED'
        note_box = 'This appointment is for an in-store visit; no charges are collected online.'
        footer_text = 'You can schedule a new visit whenever convenient at ISRA MOBILES.'
    elif event_type == RepairNotificationLog.EventType.STATUS_NO_SHOW:
        subject = f'ISRA MOBILES — Missed Repair Appointment ({appointment.reference_number})'
        heading = 'Your appointment was marked as No Show.'
        intro = (
            f'We noticed you were unable to visit during the scheduled window for appointment {appointment.reference_number}. '
            'If you still need help with your device, please book a new slot online.'
        )
        eyebrow = 'ISRA MOBILES // APPOINTMENT UPDATE'
        note_box = 'Appointments are in-store visits; booking a fresh slot ensures our technician desk reserves bench time for you.'
        footer_text = 'Book a new visit anytime under Repair Services on ISRA MOBILES.'
    else:
        raise ValueError(f'Unsupported customer repair notification event: {event_type}')

    return {
        'subject': subject,
        'text': _render_email_text(
            heading=heading,
            intro=intro,
            detail_rows=base_rows,
            note_box=note_box,
            footer_text=footer_text,
        ),
        'html': _render_email_html(
            eyebrow=eyebrow,
            heading=heading,
            intro=intro,
            detail_rows=base_rows,
            note_box=note_box,
            footer_text=footer_text,
        ),
    }


def build_staff_repair_alert_email(appointment):
    """Build staff alert email for a newly created repair appointment."""
    device_label = f'{appointment.brand_name_snapshot} {appointment.device_model_name_snapshot}'.strip()
    date_label, time_label = _format_schedule_date_and_slot(appointment)
    pricing_text = _format_pricing_snapshot_text(appointment)

    customer = appointment.customer
    customer_name = _get_customer_display_name(customer) or 'Registered Customer'
    customer_email = get_verified_customer_email(appointment) or 'No verified email'
    customer_mobile = (
        f'+91 {customer.mobile_number}'
        if getattr(customer, 'mobile_number', None)
        else 'Not provided'
    )

    detail_rows = [
        ('Appointment Reference', appointment.reference_number),
        ('Appointment Status', appointment.get_status_display()),
        ('Customer Name', customer_name),
        ('Customer Email', customer_email),
        ('Customer Mobile', customer_mobile),
        ('Device Brand & Model', device_label),
        ('Repair Service', appointment.repair_category_name_snapshot),
        ('Appointment Date', date_label),
        ('Appointment Time', time_label),
        ('Saved Pricing Snapshot', pricing_text),
    ]
    if (appointment.issue_description or '').strip():
        detail_rows.append(('Reported Issue Description', appointment.issue_description.strip()))

    subject = f'[New Repair Booking] {appointment.reference_number} · {device_label}'
    heading = f'New repair appointment received ({appointment.reference_number})'
    intro = (
        f'{customer_name} scheduled an in-store {appointment.repair_category_name_snapshot} '
        f'appointment for {device_label}. Review details below and manage status in Django Admin.'
    )

    return {
        'subject': subject,
        'text': _render_email_text(
            heading=heading,
            intro=intro,
            detail_rows=detail_rows,
            note_box='Confirm or update this appointment status inside ISRA MOBILES Store Admin.',
        ),
        'html': _render_email_html(
            eyebrow='ISRA MOBILES // NEW REPAIR APPOINTMENT',
            heading=heading,
            intro=intro,
            detail_rows=detail_rows,
            note_box='Confirm or update this appointment status inside ISRA MOBILES Store Admin.',
        ),
    }


def _sanitize_error_message(exc):
    if isinstance(exc, EmailDeliveryError):
        return str(exc)[:400] or 'Email delivery service error.'
    raw = str(exc or '').strip()
    if not raw:
        return exc.__class__.__name__
    cleaned = re.sub(r'https?://\S+', '[redacted-url]', raw)
    return f'{exc.__class__.__name__}: {cleaned}'[:400]


def _create_log_if_absent(*, appointment, audience, event_type, recipient_email, idempotency_key, context_flags=None):
    existing = RepairNotificationLog.objects.filter(idempotency_key=idempotency_key).first()
    if existing is not None:
        return existing, False

    try:
        with transaction.atomic():
            log_obj, created = RepairNotificationLog.objects.get_or_create(
                idempotency_key=idempotency_key,
                defaults={
                    'appointment': appointment,
                    'audience': audience,
                    'event_type': event_type,
                    'recipient_email': recipient_email,
                    'context_flags': context_flags or {},
                    'status': RepairNotificationLog.DeliveryStatus.PENDING,
                },
            )
            return log_obj, created
    except IntegrityError:
        return RepairNotificationLog.objects.filter(idempotency_key=idempotency_key).first(), False


def render_repair_outbox_email(outbox_entry: EmailOutbox) -> tuple[str, str, str]:
    appointment_id = outbox_entry.repair_appointment_id
    if appointment_id is None and outbox_entry.repair_log_id:
        appointment_id = outbox_entry.repair_log.appointment_id

    appointment = (
        RepairAppointment.objects
        .select_related('customer', 'customer__user')
        .filter(pk=appointment_id)
        .first()
    )
    if appointment is None:
        raise EmailProviderPermanentError('Referenced repair appointment no longer exists.')

    if outbox_entry.audience == EmailOutbox.Audience.CUSTOMER:
        verified_email = get_verified_customer_email(appointment)
        if not verified_email:
            raise EmailProviderPermanentError('Customer account has no verified active email address.')
        msg = build_customer_repair_email(
            appointment,
            event_type=outbox_entry.event_type,
            context_flags=outbox_entry.context_data,
        )
    else:
        msg = build_staff_repair_alert_email(appointment)

    return msg['subject'], msg['text'], msg['html']


def _ensure_outbox_for_repair_log(log_obj: RepairNotificationLog) -> EmailOutbox:
    existing = EmailOutbox.objects.filter(repair_log=log_obj).first()
    if existing is not None:
        return existing

    entry, created = queue_email_outbox_event(
        idempotency_key=f'repairs:{log_obj.idempotency_key}',
        source_app=EmailOutbox.SourceApp.REPAIRS,
        source_entity_id=f'repair:{log_obj.appointment_id}',
        event_type=log_obj.event_type,
        audience=log_obj.audience,
        recipient_email=log_obj.recipient_email,
        customer=getattr(log_obj.appointment, 'customer', None),
        repair_appointment=log_obj.appointment,
        repair_log=log_obj,
        subject=log_obj.subject,
        context_data=log_obj.context_flags if isinstance(log_obj.context_flags, dict) else {},
    )
    if entry.repair_log_id is None:
        entry.repair_log = log_obj
        entry.save(update_fields=['repair_log', 'updated_at'])
    return entry


def queue_booking_created_notifications(appointment):
    """
    Create persistent notification logs + EmailOutbox rows and schedule `on_commit` delivery.

    Never performs network/email delivery inside an active transaction.
    """
    queued_ids = []

    verified_customer_email = get_verified_customer_email(appointment)
    if verified_customer_email:
        cust_log, created = _create_log_if_absent(
            appointment=appointment,
            audience=RepairNotificationLog.Audience.CUSTOMER,
            event_type=RepairNotificationLog.EventType.BOOKING_CREATED,
            recipient_email=verified_customer_email,
            idempotency_key=f'appt:{appointment.id}:customer:booking_created',
        )
        if cust_log is not None and (
            created or cust_log.status != RepairNotificationLog.DeliveryStatus.SENT
        ):
            _ensure_outbox_for_repair_log(cust_log)
            queued_ids.append(cust_log.id)
    else:
        logger.info(
            'Skipping customer booking email for %s: verified active customer email unavailable.',
            appointment.reference_number,
        )

    for staff_email in get_repair_staff_emails():
        staff_log, created = _create_log_if_absent(
            appointment=appointment,
            audience=RepairNotificationLog.Audience.STAFF,
            event_type=RepairNotificationLog.EventType.STAFF_BOOKING_ALERT,
            recipient_email=staff_email,
            idempotency_key=f'appt:{appointment.id}:staff:booking_created:{staff_email}',
        )
        if staff_log is not None and (
            created or staff_log.status != RepairNotificationLog.DeliveryStatus.SENT
        ):
            _ensure_outbox_for_repair_log(staff_log)
            queued_ids.append(staff_log.id)

    if queued_ids:
        transaction.on_commit(lambda ids=list(queued_ids): dispatch_repair_notification_logs(ids))

    return queued_ids


def queue_status_changed_notification(appointment, *, new_status, actor=None):
    """
    Queue idempotent customer email notification for eligible appointment status transitions.

    Schedules dispatch strictly on transaction commit.
    """
    event_type = STATUS_TO_NOTIFICATION_EVENT.get(new_status)
    if not event_type:
        return []

    verified_customer_email = get_verified_customer_email(appointment)
    if not verified_customer_email:
        logger.info(
            'Skipping customer status email (%s) for %s: verified customer email unavailable.',
            new_status,
            appointment.reference_number,
        )
        return []

    customer_user_id = getattr(getattr(appointment, 'customer', None), 'user_id', None)
    initiated_by = (
        'customer'
        if actor is not None and getattr(actor, 'pk', None) == customer_user_id
        else 'staff'
    )

    log_obj, created = _create_log_if_absent(
        appointment=appointment,
        audience=RepairNotificationLog.Audience.CUSTOMER,
        event_type=event_type,
        recipient_email=verified_customer_email,
        idempotency_key=f'appt:{appointment.id}:customer:status:{new_status}',
        context_flags={'initiated_by': initiated_by},
    )
    if log_obj is None:
        return []

    if created or log_obj.status != RepairNotificationLog.DeliveryStatus.SENT:
        _ensure_outbox_for_repair_log(log_obj)
        transaction.on_commit(
            lambda log_id=log_obj.id: dispatch_repair_notification_logs([log_id])
        )
        return [log_obj.id]

    return []


def dispatch_repair_notification_log(
    log_id,
    *,
    allow_retry_failed=False,
    ignore_backoff=False,
):
    """
    Safely claim, send outside DB transactions via shared EmailOutbox,
    and record status for one RepairNotificationLog.

    Never deletes or re-sends historical SENT logs, and never raises back to callers.
    """
    from notifications.outbox import get_stale_sending_cutoff

    now = timezone.now()
    stale_cutoff = get_stale_sending_cutoff(now=now, lock_minutes=STALE_SENDING_LOCK_MINUTES)

    with transaction.atomic():
        log_obj = (
            RepairNotificationLog.objects
            .select_for_update()
            .select_related(
                'appointment',
                'appointment__customer',
                'appointment__customer__user',
            )
            .filter(pk=log_id)
            .first()
        )
        if log_obj is None:
            return {'sent': False, 'reason': 'not_found'}

        if log_obj.status == RepairNotificationLog.DeliveryStatus.SENT:
            return {'sent': False, 'reason': 'already_sent'}

        if log_obj.status == RepairNotificationLog.DeliveryStatus.FAILED and not allow_retry_failed:
            return {'sent': False, 'reason': 'already_failed'}

        if (
            log_obj.status == RepairNotificationLog.DeliveryStatus.SENDING
            and log_obj.last_attempt_at
            and log_obj.last_attempt_at > stale_cutoff
        ):
            return {'sent': False, 'reason': 'in_flight'}

        outbox_entry = _ensure_outbox_for_repair_log(log_obj)
        locked_outbox = EmailOutbox.objects.select_for_update().get(pk=outbox_entry.pk)

        if locked_outbox.status == EmailOutbox.Status.DELIVERED:
            if log_obj.status != RepairNotificationLog.DeliveryStatus.SENT:
                log_obj.status = RepairNotificationLog.DeliveryStatus.SENT
                log_obj.sent_at = locked_outbox.delivered_at or locked_outbox.provider_accepted_at or now
                log_obj.last_error = ''
                log_obj.save(update_fields=['status', 'sent_at', 'last_error', 'updated_at'])
            return {'sent': False, 'reason': 'already_sent'}

        if locked_outbox.status == EmailOutbox.Status.UNKNOWN:
            return {'sent': False, 'reason': 'failed', 'error': locked_outbox.failure_reason}

        if locked_outbox.status == EmailOutbox.Status.ACCEPTED_BY_PROVIDER:
            if allow_retry_failed and (
                log_obj.status == RepairNotificationLog.DeliveryStatus.FAILED
                or (
                    log_obj.status == RepairNotificationLog.DeliveryStatus.SENDING
                    and (not log_obj.last_attempt_at or log_obj.last_attempt_at <= stale_cutoff)
                )
            ):
                # Support explicit legacy repair-log resets for manual retry / stale lock tests.
                locked_outbox.status = EmailOutbox.Status.FAILED
                locked_outbox.next_retry_at = now
                if locked_outbox.attempt_count >= MAX_EMAIL_RETRY_ATTEMPTS:
                    locked_outbox.attempt_count = MAX_EMAIL_RETRY_ATTEMPTS - 1
                locked_outbox.save(
                    update_fields=['status', 'next_retry_at', 'attempt_count', 'updated_at']
                )
            else:
                if log_obj.status != RepairNotificationLog.DeliveryStatus.SENT:
                    log_obj.status = RepairNotificationLog.DeliveryStatus.SENT
                    log_obj.sent_at = locked_outbox.provider_accepted_at or now
                    log_obj.last_error = ''
                    log_obj.save(update_fields=['status', 'sent_at', 'last_error', 'updated_at'])
                return {'sent': False, 'reason': 'already_sent'}

        if (
            allow_retry_failed
            and log_obj.status == RepairNotificationLog.DeliveryStatus.FAILED
            and locked_outbox.status == EmailOutbox.Status.FAILED
            and locked_outbox.next_retry_at is not None
        ):
            locked_outbox.last_attempt_at = log_obj.last_attempt_at
            locked_outbox.save(update_fields=['last_attempt_at', 'updated_at'])

        if (
            log_obj.status == RepairNotificationLog.DeliveryStatus.SENDING
            and (not log_obj.last_attempt_at or log_obj.last_attempt_at <= stale_cutoff)
        ):
            locked_outbox.status = EmailOutbox.Status.SENDING
            locked_outbox.last_attempt_at = log_obj.last_attempt_at or stale_cutoff
            locked_outbox.save(update_fields=['status', 'last_attempt_at', 'updated_at'])

        outbox_id = locked_outbox.id
        appointment_ref = log_obj.appointment.reference_number
        event_type = log_obj.event_type
        recipient_email = log_obj.recipient_email

    # Delegate send strictly outside DB transactions using repair module's provider lookup
    result = dispatch_email_outbox_entry(
        outbox_id,
        allow_retry_failed=allow_retry_failed,
        ignore_backoff=ignore_backoff,
        provider_resolver=lambda: get_email_otp_provider(),
    )

    if result is None:
        return {'sent': False, 'reason': 'not_found'}

    if result.status in (
        EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
        EmailOutbox.Status.DELIVERED,
    ):
        return {'sent': True, 'reason': 'sent'}

    safe_err = _sanitize_error_message(result.failure_reason or 'Email delivery failed.')
    logger.warning(
        'Repair email notification failed [log=%s ref=%s event=%s recipient=%s]: %s',
        log_id,
        appointment_ref,
        event_type,
        recipient_email,
        safe_err,
    )
    return {'sent': False, 'reason': 'failed', 'error': safe_err}


def dispatch_repair_notification_logs(log_ids):
    results = []
    for log_id in log_ids:
        results.append(dispatch_repair_notification_log(log_id, allow_retry_failed=False))
    return results


def retry_repair_notification_log(log_id):
    """Safely retry one failed/pending notification log without risking duplicate sends."""
    return dispatch_repair_notification_log(
        log_id,
        allow_retry_failed=True,
        ignore_backoff=True,
    )


def get_retryable_repair_notification_q(now=None):
    """Return a Q filter matching failed logs or abandoned stale SENDING locks."""
    from notifications.outbox import get_stale_sending_cutoff

    stale_cutoff = get_stale_sending_cutoff(now=now, lock_minutes=STALE_SENDING_LOCK_MINUTES)
    return (
        Q(status=RepairNotificationLog.DeliveryStatus.FAILED)
        | Q(
            status=RepairNotificationLog.DeliveryStatus.SENDING,
            last_attempt_at__lte=stale_cutoff,
        )
        | Q(
            status=RepairNotificationLog.DeliveryStatus.SENDING,
            last_attempt_at__isnull=True,
        )
    )


def retry_failed_repair_notifications(*, limit=100):
    """Retry failed or stale-locked repair notifications safely in chronological order."""
    failed_ids = list(
        RepairNotificationLog.objects
        .filter(get_retryable_repair_notification_q())
        .order_by('created_at', 'id')
        .values_list('id', flat=True)[:limit]
    )
    sent_count = 0
    failed_count = 0
    for log_id in failed_ids:
        outcome = retry_repair_notification_log(log_id)
        if outcome.get('sent'):
            sent_count += 1
        elif outcome.get('reason') == 'failed':
            failed_count += 1
    return {
        'checked': len(failed_ids),
        'sent': sent_count,
        'failed': failed_count,
    }
