from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from inventory.services import (
    deduct_reserved_stock_for_order,
    release_reserved_stock_for_order,
)
from notifications.services import notify_order_status_changed
from .emails import queue_order_email_notifications
from .models import Order, OrderStatusHistory


class OrderCancellationError(Exception):
    """Raised when an authenticated customer cannot cancel an order in its current state."""

    def __init__(self, message, *, status_code=409, code='order_not_cancellable', order=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.order = order


def get_order_payment_flags(order, *, attempts=None, manual_upi_payments=None):
    """Compute reconciliation and payment-in-flight flags using prefetched or locked rows."""
    attempt_list = (
        list(attempts)
        if attempts is not None
        else list(order.payment_attempts.all())
    )
    upi_list = (
        list(manual_upi_payments)
        if manual_upi_payments is not None
        else list(order.manual_upi_payments.all())
    )
    return {
        'has_captured_attempt': any(a.status == 'captured' for a in attempt_list),
        'has_authorized_attempt': any(a.status == 'authorized' for a in attempt_list),
        'has_unknown_attempt': any(a.status == 'unknown' for a in attempt_list),
        'has_verified_upi': any(u.status == 'verified' for u in upi_list),
        'has_pending_upi': any(u.status == 'pending_verification' for u in upi_list),
        'has_unresolved_recovery': (
            any(a.status == 'needs_recovery' for a in attempt_list)
            or any(u.status == 'needs_recovery' for u in upi_list)
        ),
        'has_resolved_recovery': (
            any(a.status == 'recovery_resolved' for a in attempt_list)
            or any(u.status == 'recovery_resolved' for u in upi_list)
        ),
    }


def evaluate_customer_cancellation(order, *, attempts=None, manual_upi_payments=None):
    """Single source of truth for whether an order is eligible for self-cancellation."""
    flags = get_order_payment_flags(
        order,
        attempts=attempts,
        manual_upi_payments=manual_upi_payments,
    )

    if order.order_status == Order.OrderStatus.CANCELLED:
        if order.expired_at is not None:
            return (
                False,
                'already_expired',
                'This order already expired because payment was not completed in time.',
            )
        return (False, 'already_cancelled', 'This order is already cancelled.')

    if (
        order.payment_status == Order.PaymentStatus.PAID
        or flags['has_captured_attempt']
        or flags['has_verified_upi']
    ):
        return (
            False,
            'already_paid',
            'Paid orders cannot be cancelled online. Please contact ISRA MOBILES for assistance.',
        )

    if order.payment_status == Order.PaymentStatus.REFUNDED:
        return (
            False,
            'order_not_cancellable',
            'Refunded orders cannot be cancelled.',
        )

    if (
        order.payment_status == Order.PaymentStatus.PENDING_VERIFICATION
        or flags['has_pending_upi']
    ):
        return (
            False,
            'payment_verification_pending',
            'Your UPI payment reference is currently awaiting verification by our team. Cancellation is unavailable while verification is in progress.',
        )

    if flags['has_authorized_attempt']:
        return (
            False,
            'payment_authorization_pending',
            'Online payment authorization is currently in progress. Please wait a moment and refresh.',
        )

    if flags['has_unknown_attempt']:
        return (
            False,
            'payment_outcome_unknown',
            'We are still confirming an earlier payment request with the gateway. Please refresh order status before cancelling or paying again.',
        )

    cancellable_statuses = (
        (Order.OrderStatus.PENDING, Order.OrderStatus.CONFIRMED)
        if order.payment_method == Order.PaymentMethod.PAY_ON_DELIVERY
        else (Order.OrderStatus.PENDING,)
    )
    if order.order_status not in cancellable_statuses:
        return (
            False,
            'order_not_cancellable',
            f'Orders in "{order.get_order_status_display()}" status can no longer be cancelled.',
        )

    return (True, 'eligible', '')

ORDER_STATUS_TO_EMAIL_EVENT = {
    Order.OrderStatus.CONFIRMED: 'order_confirmed',
    Order.OrderStatus.READY_FOR_PICKUP: 'order_ready_for_pickup',
    Order.OrderStatus.SHIPPED: 'order_shipped',
    Order.OrderStatus.DELIVERED: 'order_delivered',
    Order.OrderStatus.PICKED_UP: 'order_picked_up',
    Order.OrderStatus.CANCELLED: 'order_cancelled',
}

HOME_DELIVERY_TRANSITIONS = {
    Order.OrderStatus.PENDING: (
        Order.OrderStatus.CONFIRMED,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.CONFIRMED: (
        Order.OrderStatus.PROCESSING,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.PROCESSING: (
        Order.OrderStatus.SHIPPED,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.SHIPPED: (
        Order.OrderStatus.DELIVERED,
    ),
    Order.OrderStatus.DELIVERED: (),
    Order.OrderStatus.CANCELLED: (),
}

STORE_PICKUP_TRANSITIONS = {
    Order.OrderStatus.PENDING: (
        Order.OrderStatus.CONFIRMED,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.CONFIRMED: (
        Order.OrderStatus.PROCESSING,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.PROCESSING: (
        Order.OrderStatus.READY_FOR_PICKUP,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.READY_FOR_PICKUP: (
        Order.OrderStatus.PICKED_UP,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.PICKED_UP: (),
    Order.OrderStatus.CANCELLED: (),
}

FULFILMENT_TRANSITION_MAPS = {
    Order.FulfilmentMethod.HOME_DELIVERY: HOME_DELIVERY_TRANSITIONS,
    Order.FulfilmentMethod.STORE_PICKUP: STORE_PICKUP_TRANSITIONS,
}


def get_transition_map_for_order(order):
    return FULFILMENT_TRANSITION_MAPS.get(
        order.fulfilment_method,
        HOME_DELIVERY_TRANSITIONS,
    )


def get_allowed_next_statuses(order):
    transition_map = get_transition_map_for_order(order)
    return list(transition_map.get(order.order_status, ()))


def get_allowed_statuses_for_fulfilment(fulfilment_method):
    transition_map = FULFILMENT_TRANSITION_MAPS.get(
        fulfilment_method,
        HOME_DELIVERY_TRANSITIONS,
    )
    return list(transition_map.keys())


def validate_status_transition(order, new_status):
    valid_choices = {choice[0] for choice in Order.OrderStatus.choices}
    if new_status not in valid_choices:
        raise ValidationError(f'"{new_status}" is not a valid order status.')

    if new_status == order.order_status:
        return

    allowed_for_fulfilment = get_allowed_statuses_for_fulfilment(
        order.fulfilment_method
    )
    if new_status not in allowed_for_fulfilment:
        raise ValidationError(
            f'Status "{Order.OrderStatus(new_status).label}" is not valid for '
            f'{order.get_fulfilment_method_display()} orders.'
        )

    allowed_next = get_allowed_next_statuses(order)
    if new_status not in allowed_next:
        if not allowed_next:
            raise ValidationError(
                f'Orders in "{order.get_order_status_display()}" status '
                'cannot be changed further.'
            )
        allowed_labels = ', '.join(
            Order.OrderStatus(status).label for status in allowed_next
        )
        raise ValidationError(
            f'Cannot transition order from "{order.get_order_status_display()}" '
            f'to "{Order.OrderStatus(new_status).label}". '
            f'Allowed next status(es): {allowed_labels}.'
        )

    if (
        order.payment_method in (
            Order.PaymentMethod.RAZORPAY,
            Order.PaymentMethod.UPI_QR,
        )
        and order.payment_status != Order.PaymentStatus.PAID
        and new_status != Order.OrderStatus.CANCELLED
    ):
        if order.payment_method == Order.PaymentMethod.UPI_QR:
            raise ValidationError(
                'UPI QR orders cannot be confirmed or fulfilled until an authorised '
                'administrator verifies the incoming payment and marks it paid.'
            )
        if order.payment_expires_at and timezone.now() >= order.payment_expires_at:
            raise ValidationError(
                'This unpaid online order has expired and cannot be confirmed or fulfilled. '
                'Cancel it to release reserved stock.'
            )
        raise ValidationError(
            'Online payment orders cannot be confirmed or fulfilled until payment is verified as paid.'
        )


def transition_order_status(
    order,
    new_status,
    *,
    changed_by=None,
    note='',
    is_customer_visible=False,
    is_auto_expired=False,
    cancellation_reason='',
):
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if new_status == locked_order.order_status:
            raise ValidationError('Select a different status to record a transition.')

        validate_status_transition(locked_order, new_status)

        now = timezone.now()
        previous_status = locked_order.order_status
        locked_order.order_status = new_status

        if new_status == Order.OrderStatus.CANCELLED:
            locked_order.cancelled_at = locked_order.cancelled_at or now
            if is_auto_expired:
                locked_order.expired_at = locked_order.expired_at or locked_order.cancelled_at

            safe_public_reason = (cancellation_reason or '').strip()
            if not safe_public_reason:
                if is_auto_expired:
                    safe_public_reason = 'Order cancelled automatically because the online payment window expired.'
                elif is_customer_visible and (note or '').strip():
                    safe_public_reason = str(note).strip()
                else:
                    safe_public_reason = 'Cancelled by store administrator.'
            if not locked_order.cancellation_reason:
                locked_order.cancellation_reason = safe_public_reason[:255]

            locked_order.save(
                update_fields=[
                    'order_status',
                    'cancelled_at',
                    'expired_at',
                    'cancellation_reason',
                    'updated_at',
                ]
            )

            # Always expire active child payment rows BEFORE releasing inventory (Order -> Payment -> Inventory)
            if locked_order.payment_method == Order.PaymentMethod.RAZORPAY:
                from payments.models import PaymentAttempt

                PaymentAttempt.objects.select_for_update().filter(
                    order=locked_order,
                    status=PaymentAttempt.Status.CREATED,
                ).update(
                    status=PaymentAttempt.Status.EXPIRED,
                    failure_reason=(
                        safe_public_reason[:255]
                        or 'Order cancelled before payment completion.'
                    ),
                    updated_at=now,
                )
            elif locked_order.payment_method == Order.PaymentMethod.UPI_QR:
                from payments.services import expire_manual_upi_for_order

                expire_manual_upi_for_order(
                    locked_order,
                    actor=changed_by,
                    note=safe_public_reason or f'Order {locked_order.order_number} cancelled before payment approval.',
                )

            release_reserved_stock_for_order(
                locked_order,
                user=changed_by,
                reason=note or safe_public_reason or f'Released reservation on cancellation of order {locked_order.order_number}',
            )
        else:
            locked_order.save(update_fields=['order_status', 'updated_at'])

            if (
                locked_order.fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY
                and new_status == Order.OrderStatus.SHIPPED
            ) or (
                locked_order.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP
                and new_status == Order.OrderStatus.PICKED_UP
            ):
                deduct_reserved_stock_for_order(
                    locked_order,
                    user=changed_by,
                    reason=note or f'Stock deducted on {new_status.replace("_", " ")} for order {locked_order.order_number}',
                )

        history_entry = OrderStatusHistory.objects.create(
            order=locked_order,
            previous_status=previous_status,
            new_status=new_status,
            changed_by=changed_by,
            note=(note or '').strip(),
            is_customer_visible=bool(is_customer_visible),
        )

        notify_order_status_changed(
            locked_order,
            history_entry=history_entry,
            is_auto_expired=is_auto_expired,
        )

        email_event = ORDER_STATUS_TO_EMAIL_EVENT.get(new_status)
        if new_status == Order.OrderStatus.CANCELLED and is_auto_expired:
            email_event = 'order_expired_cancelled'
        if email_event:
            customer_note = history_entry.note if history_entry.is_customer_visible else ''
            context_payload = {'customer_note': customer_note} if customer_note else {}
            extra_rows = (
                [('Cancellation Reason', locked_order.cancellation_reason)]
                if new_status == Order.OrderStatus.CANCELLED and locked_order.cancellation_reason
                else None
            )
            queue_order_email_notifications(
                locked_order,
                event=email_event,
                context_data=context_payload,
                extra_rows=extra_rows,
            )

    order.order_status = locked_order.order_status
    order.stock_state = locked_order.stock_state
    order.cancelled_at = locked_order.cancelled_at
    order.expired_at = locked_order.expired_at
    order.cancellation_reason = locked_order.cancellation_reason
    order.updated_at = locked_order.updated_at
    return locked_order, history_entry


def cancel_customer_order(order_number, *, customer, reason=''):
    """Atomically validate and cancel an eligible unpaid order owned by the authenticated customer."""
    if customer is None or not getattr(customer, 'is_active', False):
        raise OrderCancellationError(
            'An active customer account is required.',
            status_code=403,
            code='authentication_required',
        )

    cleaned_reason = ' '.join(str(reason or '').split())[:180]
    customer_visible_reason = (
        f'Cancelled by customer: {cleaned_reason}'
        if cleaned_reason
        else 'Cancelled by customer.'
    )

    from payments.models import ManualUPIPayment, PaymentAttempt

    with transaction.atomic():
        locked_order = (
            Order.objects
            .select_for_update()
            .filter(order_number=order_number, customer=customer)
            .first()
        )
        if locked_order is None:
            return None

        attempts = list(
            PaymentAttempt.objects
            .select_for_update()
            .filter(order=locked_order)
            .order_by('id')
        )
        upi_subs = list(
            ManualUPIPayment.objects
            .select_for_update()
            .filter(order=locked_order)
            .order_by('id')
        )

        allowed, code, message = evaluate_customer_cancellation(
            locked_order,
            attempts=attempts,
            manual_upi_payments=upi_subs,
        )
        if not allowed:
            raise OrderCancellationError(
                message,
                status_code=409,
                code=code,
                order=locked_order,
            )

        updated_order, _ = transition_order_status(
            locked_order,
            Order.OrderStatus.CANCELLED,
            changed_by=customer.user,
            note=customer_visible_reason,
            is_customer_visible=True,
            cancellation_reason=customer_visible_reason,
        )
        return updated_order
