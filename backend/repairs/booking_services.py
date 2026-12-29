"""
Concurrency-safe repair appointment scheduling, slot generation, and lifecycle services.

Timezone policy:
- All appointment dates, working-hour windows, and past-slot validations evaluate in
  `Asia/Kolkata` (`SHOP_TIMEZONE`).

Overbooking & Concurrency Protection (PostgreSQL):
- `create_repair_appointment` runs inside `transaction.atomic()` and acquires a
  `SELECT ... FOR UPDATE` row lock on `RepairTimeSlot(appointment_date, start_time)`.
- If the `RepairTimeSlot` row does not yet exist, it is created inside a nested
  savepoint catching `IntegrityError`, then re-fetched with `.select_for_update()`.
- Under PostgreSQL `READ COMMITTED`, simultaneous transactions targeting the same
  slot serialize on that locked slot row before counting active appointments, so
  `active_count < capacity` can never be bypassed even when starting from 0 bookings.
- Database partial `UniqueConstraint` `repairs_unique_customer_active_slot_booking`
  additionally prevents duplicate active bookings by the same customer in one slot.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.utils import timezone
from .models import (
    RepairAppointment,
    RepairClosedDate,
    RepairScheduleConfig,
    RepairTimeSlot,
    RepairWeeklyHours,
    SHOP_TIMEZONE,
)
from .notifications import (
    queue_booking_created_notifications,
    queue_status_changed_notification,
)
from .services import resolve_repair_price_for_model

OCCUPYING_APPOINTMENT_STATUSES = (
    RepairAppointment.AppointmentStatus.PENDING,
    RepairAppointment.AppointmentStatus.CONFIRMED,
)

ALLOWED_APPOINTMENT_TRANSITIONS = {
    RepairAppointment.AppointmentStatus.PENDING: (
        RepairAppointment.AppointmentStatus.CONFIRMED,
        RepairAppointment.AppointmentStatus.CANCELLED,
        RepairAppointment.AppointmentStatus.NO_SHOW,
    ),
    RepairAppointment.AppointmentStatus.CONFIRMED: (
        RepairAppointment.AppointmentStatus.COMPLETED,
        RepairAppointment.AppointmentStatus.CANCELLED,
        RepairAppointment.AppointmentStatus.NO_SHOW,
    ),
    RepairAppointment.AppointmentStatus.CANCELLED: (),
    RepairAppointment.AppointmentStatus.COMPLETED: (),
    RepairAppointment.AppointmentStatus.NO_SHOW: (),
}


class AppointmentBookingError(Exception):
    """Structured domain error for appointment validation, conflicts, or lifecycle checks."""

    def __init__(self, message, *, status_code=400, code='booking_error', field='detail'):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.field = field


def get_ist_now():
    """Return current timezone-aware datetime converted to Asia/Kolkata."""
    return timezone.now().astimezone(SHOP_TIMEZONE)


def _generate_time_windows(target_date, opening_time, closing_time, duration_minutes):
    start_dt = datetime.combine(target_date, opening_time, tzinfo=SHOP_TIMEZONE)
    close_dt = datetime.combine(target_date, closing_time, tzinfo=SHOP_TIMEZONE)
    step = timedelta(minutes=duration_minutes)

    windows = []
    cursor = start_dt
    while cursor + step <= close_dt:
        windows.append((cursor.time(), (cursor + step).time()))
        cursor += step
    return windows


def _resolve_schedule_for_date(target_date):
    ist_now = get_ist_now()
    ist_today = ist_now.date()
    ist_time = ist_now.time()

    config = (
        RepairScheduleConfig.objects
        .filter(is_active=True)
        .order_by('-updated_at', '-id')
        .first()
    )
    window_days = config.booking_window_days if config is not None else None

    if target_date < ist_today:
        return {
            'is_valid_date': False,
            'is_past_date': True,
            'is_open': False,
            'reason': 'Past dates cannot be booked.',
            'ist_now': ist_now,
            'ist_today': ist_today,
            'ist_time': ist_time,
            'booking_window_days': window_days,
            'duration_minutes': None,
            'capacity': 0,
            'windows': [],
        }

    if (
        config is not None
        and target_date > ist_today + timedelta(days=config.booking_window_days)
    ):
        return {
            'is_valid_date': False,
            'is_past_date': False,
            'is_open': False,
            'reason': f'Appointments can be booked up to {config.booking_window_days} days in advance.',
            'ist_now': ist_now,
            'ist_today': ist_today,
            'ist_time': ist_time,
            'booking_window_days': window_days,
            'duration_minutes': None,
            'capacity': 0,
            'windows': [],
        }

    closed_entry = RepairClosedDate.objects.filter(
        date=target_date,
        is_active=True,
    ).first()
    if closed_entry is not None:
        return {
            'is_valid_date': True,
            'is_past_date': False,
            'is_open': False,
            'reason': closed_entry.reason or 'The repair desk is closed on this date.',
            'ist_now': ist_now,
            'ist_today': ist_today,
            'ist_time': ist_time,
            'booking_window_days': window_days,
            'duration_minutes': None,
            'capacity': 0,
            'windows': [],
        }

    weekly = RepairWeeklyHours.objects.filter(weekday=target_date.weekday()).first()
    if weekly is None or not weekly.is_open or not weekly.opening_time or not weekly.closing_time:
        return {
            'is_valid_date': True,
            'is_past_date': False,
            'is_open': False,
            'reason': 'The repair desk is closed on this weekday.',
            'ist_now': ist_now,
            'ist_today': ist_today,
            'ist_time': ist_time,
            'booking_window_days': window_days,
            'duration_minutes': None,
            'capacity': 0,
            'windows': [],
        }

    duration = weekly.slot_duration_minutes or (
        config.slot_duration_minutes if config is not None else None
    )
    capacity = weekly.max_bookings_per_slot or (
        config.max_bookings_per_slot if config is not None else None
    )
    if not duration or duration <= 0 or not capacity or capacity <= 0:
        return {
            'is_valid_date': True,
            'is_past_date': False,
            'is_open': False,
            'reason': 'Repair appointment slot settings are not yet configured for this day.',
            'ist_now': ist_now,
            'ist_today': ist_today,
            'ist_time': ist_time,
            'booking_window_days': window_days,
            'duration_minutes': None,
            'capacity': 0,
            'windows': [],
        }

    windows = _generate_time_windows(
        target_date,
        weekly.opening_time,
        weekly.closing_time,
        duration,
    )
    return {
        'is_valid_date': True,
        'is_past_date': False,
        'is_open': bool(windows),
        'reason': '' if windows else 'No complete slots fit within configured working hours.',
        'ist_now': ist_now,
        'ist_today': ist_today,
        'ist_time': ist_time,
        'booking_window_days': window_days,
        'duration_minutes': duration,
        'capacity': capacity,
        'opening_time': weekly.opening_time,
        'closing_time': weekly.closing_time,
        'windows': windows,
    }


def _format_slot_label(start_time, end_time):
    return f'{start_time.strftime("%I:%M %p")} - {end_time.strftime("%I:%M %p")}'


def get_availability_for_date(target_date):
    """
    Compute available repair appointment slots and remaining capacity for `target_date` in Asia/Kolkata.

    Rejects past dates (`target_date < ist_today`) and out-of-window dates cleanly.
    """
    schedule = _resolve_schedule_for_date(target_date)
    if schedule['is_past_date']:
        raise AppointmentBookingError(
            schedule['reason'],
            status_code=400,
            code='past_date',
            field='date',
        )
    if not schedule['is_valid_date']:
        raise AppointmentBookingError(
            schedule['reason'],
            status_code=400,
            code='unavailable_date',
            field='date',
        )

    weekday_name = RepairWeeklyHours.Weekday(target_date.weekday()).label
    window_days = schedule.get('booking_window_days')
    max_date_iso = (
        (schedule['ist_today'] + timedelta(days=window_days)).isoformat()
        if window_days
        else None
    )
    base = {
        'date': target_date.isoformat(),
        'weekday': weekday_name,
        'timezone': 'Asia/Kolkata',
        'min_date': schedule['ist_today'].isoformat(),
        'max_date': max_date_iso,
        'booking_window_days': window_days,
        'is_open': schedule['is_open'],
        'slot_duration_minutes': schedule['duration_minutes'],
        'max_bookings_per_slot': schedule['capacity'] if schedule['is_open'] else None,
        'reason': schedule['reason'],
    }

    if not schedule['is_open']:
        return {**base, 'slots': []}

    counts_by_start = {
        row['start_time']: row['total']
        for row in (
            RepairAppointment.objects
            .filter(
                appointment_date=target_date,
                status__in=OCCUPYING_APPOINTMENT_STATUSES,
            )
            .values('start_time')
            .annotate(total=Count('id'))
        )
    }

    is_today = target_date == schedule['ist_today']
    ist_time = schedule['ist_time']
    capacity = schedule['capacity']

    slots = []
    for slot_start, slot_end in schedule['windows']:
        if is_today and slot_start <= ist_time:
            continue

        booked = counts_by_start.get(slot_start, 0)
        remaining = max(0, capacity - booked)
        slots.append({
            'start_time': slot_start.strftime('%H:%M:%S'),
            'end_time': slot_end.strftime('%H:%M:%S'),
            'label': _format_slot_label(slot_start, slot_end),
            'capacity': capacity,
            'booked_count': booked,
            'remaining_capacity': remaining,
            'is_available': remaining > 0,
        })

    if not slots and not base['reason']:
        base['reason'] = 'No upcoming appointment slots remain for this date.'

    return {**base, 'slots': slots}


def _acquire_slot_lock(appointment_date, start_time, end_time):
    """Ensure a persisted `RepairTimeSlot` exists and lock it with `SELECT ... FOR UPDATE`."""
    slot_obj = (
        RepairTimeSlot.objects
        .select_for_update()
        .filter(appointment_date=appointment_date, start_time=start_time)
        .first()
    )
    if slot_obj is not None:
        return slot_obj

    try:
        with transaction.atomic():
            RepairTimeSlot.objects.create(
                appointment_date=appointment_date,
                start_time=start_time,
                end_time=end_time,
                booked_count=0,
            )
    except IntegrityError:
        pass

    return RepairTimeSlot.objects.select_for_update().get(
        appointment_date=appointment_date,
        start_time=start_time,
    )


def create_repair_appointment(
    *,
    customer,
    device_model,
    repair_category,
    appointment_date,
    start_time,
    issue_description='',
):
    """
    Create an in-store repair appointment atomically with row-level PostgreSQL locking
    and an immutable pricing snapshot from `resolve_repair_price_for_model`.
    """
    if customer is None or not customer.is_active or not customer.user.is_active:
        raise AppointmentBookingError(
            'An active authenticated customer account is required to book an appointment.',
            status_code=403,
            code='inactive_customer',
        )

    if (
        device_model is None
        or not device_model.is_active
        or not device_model.brand.is_active
    ):
        raise AppointmentBookingError(
            'Selected device model is unavailable or inactive.',
            status_code=400,
            code='invalid_device_model',
            field='device_model',
        )

    if repair_category is None or not repair_category.is_active:
        raise AppointmentBookingError(
            'Selected repair category is unavailable or inactive.',
            status_code=400,
            code='invalid_repair_category',
            field='repair_category',
        )

    cleaned_issue = (issue_description or '').strip()

    # Pre-check schedule & resolve authoritative catalogue pricing before acquiring write lock
    pre_schedule = _resolve_schedule_for_date(appointment_date)
    if pre_schedule['is_past_date']:
        raise AppointmentBookingError(
            pre_schedule['reason'],
            status_code=400,
            code='past_date',
            field='appointment_date',
        )
    if not pre_schedule['is_valid_date'] or not pre_schedule['is_open']:
        raise AppointmentBookingError(
            pre_schedule['reason'] or 'Appointments are not available on the selected date.',
            status_code=400,
            code='closed_date',
            field='appointment_date',
        )

    matched_window = next(
        (
            (s, e)
            for s, e in pre_schedule['windows']
            if s == start_time
        ),
        None,
    )
    if matched_window is None:
        raise AppointmentBookingError(
            'Requested start time does not match a valid appointment slot for this date.',
            status_code=400,
            code='invalid_slot',
            field='start_time',
        )

    slot_start, slot_end = matched_window
    if appointment_date == pre_schedule['ist_today'] and slot_start <= pre_schedule['ist_time']:
        raise AppointmentBookingError(
            'Past time slots cannot be booked.',
            status_code=400,
            code='past_slot',
            field='start_time',
        )

    resolved_pricing = resolve_repair_price_for_model(device_model, repair_category)
    raw_price = resolved_pricing['price']
    quoted_price = (
        Decimal(raw_price).quantize(Decimal('0.01'))
        if raw_price is not None
        else None
    )

    with transaction.atomic():
        slot_obj = _acquire_slot_lock(appointment_date, slot_start, slot_end)

        # Re-validate schedule inside transaction in case Admin edited closed dates/capacity concurrently
        live_schedule = _resolve_schedule_for_date(appointment_date)
        if not live_schedule['is_valid_date'] or not live_schedule['is_open']:
            raise AppointmentBookingError(
                live_schedule['reason'] or 'Selected date is no longer available.',
                status_code=400,
                code='closed_date',
                field='appointment_date',
            )
        if (slot_start, slot_end) not in live_schedule['windows']:
            raise AppointmentBookingError(
                'Selected slot is no longer offered under current working hours.',
                status_code=400,
                code='invalid_slot',
                field='start_time',
            )

        if RepairAppointment.objects.filter(
            customer=customer,
            appointment_date=appointment_date,
            start_time=slot_start,
            status__in=OCCUPYING_APPOINTMENT_STATUSES,
        ).exists():
            raise AppointmentBookingError(
                'You already have an active appointment booked for this date and time slot.',
                status_code=409,
                code='duplicate_booking',
                field='start_time',
            )

        active_count = RepairAppointment.objects.filter(
            appointment_date=appointment_date,
            start_time=slot_start,
            status__in=OCCUPYING_APPOINTMENT_STATUSES,
        ).count()

        capacity = live_schedule['capacity']
        if active_count >= capacity:
            raise AppointmentBookingError(
                'This appointment slot is already full. Please select another time slot.',
                status_code=409,
                code='slot_full',
                field='start_time',
            )

        try:
            appointment = RepairAppointment.objects.create(
                customer=customer,
                device_model=device_model,
                repair_category=repair_category,
                slot=slot_obj,
                brand_name_snapshot=device_model.brand.name,
                device_model_name_snapshot=device_model.name,
                repair_category_name_snapshot=repair_category.name,
                issue_description=cleaned_issue,
                appointment_date=appointment_date,
                start_time=slot_start,
                end_time=slot_end,
                status=RepairAppointment.AppointmentStatus.PENDING,
                price_type=resolved_pricing['price_type'],
                quoted_price=quoted_price,
                pricing_source=resolved_pricing['pricing_source'],
                pricing_description=resolved_pricing['description'] or '',
                estimated_duration_minutes=resolved_pricing['estimated_duration_minutes'],
                warranty_days=resolved_pricing['warranty_days'],
                part_quality=resolved_pricing['part_quality'] or '',
            )
        except IntegrityError as exc:
            raise AppointmentBookingError(
                'Unable to complete booking due to a conflicting submission for this slot.',
                status_code=409,
                code='duplicate_booking',
                field='start_time',
            ) from exc

        slot_obj.booked_count = active_count + 1
        if slot_obj.end_time != slot_end:
            slot_obj.end_time = slot_end
            slot_obj.save(update_fields=['booked_count', 'end_time', 'updated_at'])
        else:
            slot_obj.save(update_fields=['booked_count', 'updated_at'])

        queue_booking_created_notifications(appointment)

    return appointment


def get_allowed_next_appointment_statuses(appointment):
    return list(ALLOWED_APPOINTMENT_TRANSITIONS.get(appointment.status, ()))


def validate_appointment_status_transition(appointment, new_status, *, allow_same_status=True):
    valid = {choice[0] for choice in RepairAppointment.AppointmentStatus.choices}
    if new_status not in valid:
        raise ValidationError(f'"{new_status}" is not a valid appointment status.')

    if new_status == appointment.status:
        if allow_same_status:
            return
        if appointment.status == RepairAppointment.AppointmentStatus.CANCELLED:
            raise ValidationError('This appointment has already been cancelled.')
        raise ValidationError(
            f'Appointment is already in "{appointment.get_status_display()}" status.'
        )

    allowed = ALLOWED_APPOINTMENT_TRANSITIONS.get(appointment.status, ())
    if new_status not in allowed:
        if not allowed:
            raise ValidationError(
                f'Appointments in "{appointment.get_status_display()}" status cannot be modified further.'
            )
        allowed_labels = ', '.join(
            RepairAppointment.AppointmentStatus(code).label for code in allowed
        )
        raise ValidationError(
            f'Cannot transition appointment from "{appointment.get_status_display()}" to '
            f'"{RepairAppointment.AppointmentStatus(new_status).label}". Allowed: {allowed_labels}.'
        )


def transition_appointment_status(
    appointment,
    new_status,
    *,
    actor=None,
    reason='',
    allow_same_status=True,
):
    """Transition appointment status safely inside a transaction and sync slot occupancy count."""
    cleaned_reason = (reason or '').strip()

    with transaction.atomic():
        locked_appt = RepairAppointment.objects.select_for_update().get(pk=appointment.pk)
        slot_obj = None
        if locked_appt.slot_id:
            slot_obj = RepairTimeSlot.objects.select_for_update().get(pk=locked_appt.slot_id)

        validate_appointment_status_transition(
            locked_appt,
            new_status,
            allow_same_status=allow_same_status,
        )
        if new_status == locked_appt.status:
            return locked_appt

        locked_appt.status = new_status
        update_fields = ['status', 'updated_at']

        if new_status == RepairAppointment.AppointmentStatus.CANCELLED:
            locked_appt.cancelled_at = timezone.now()
            if actor is not None and getattr(actor, 'pk', None):
                locked_appt.cancelled_by = actor
                update_fields.append('cancelled_by')
            if cleaned_reason:
                locked_appt.cancellation_reason = cleaned_reason
                update_fields.append('cancellation_reason')
            update_fields.append('cancelled_at')

        locked_appt.save(update_fields=update_fields)

        if slot_obj is not None:
            remaining_active = RepairAppointment.objects.filter(
                appointment_date=locked_appt.appointment_date,
                start_time=locked_appt.start_time,
                status__in=OCCUPYING_APPOINTMENT_STATUSES,
            ).count()
            slot_obj.booked_count = remaining_active
            slot_obj.save(update_fields=['booked_count', 'updated_at'])

        queue_status_changed_notification(
            locked_appt,
            new_status=new_status,
            actor=actor,
        )

    return locked_appt
