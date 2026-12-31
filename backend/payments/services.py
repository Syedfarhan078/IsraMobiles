import hashlib
import hmac
import json
import logging
import re
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from notifications.services import (
    notify_late_payment_reconciliation,
    notify_manual_upi_rejected,
    notify_payment_captured,
    notify_payment_failed,
    notify_payment_outcome_unknown,
)
from orders.emails import queue_order_email_notifications, send_order_emails
from orders.lifecycle import transition_order_status
from orders.models import Order, OrderStatusHistory
from .gateway import (
    PaymentConfigurationError,
    PaymentGatewayError,
    PaymentGatewayTimeoutError,
    SignatureVerificationError,
    get_payment_gateway,
)
from .models import (
    ManualUPIPayment,
    ManualUPIPaymentAuditLog,
    MerchantUPIQRConfig,
    PaymentAttempt,
    PaymentAttemptAuditLog,
    WebhookEvent,
)

logger = logging.getLogger(__name__)


class PaymentStateError(Exception):
    """Raised when an order's current state cannot accept payment actions."""

    def __init__(self, message, *, status_code=400, code='invalid_payment_state'):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class PaymentExpiredError(PaymentStateError):
    """Raised when an unpaid online order has passed its payment window."""

    def __init__(self, message, *, submission=None, order=None):
        super().__init__(message, status_code=410, code='order_payment_expired')
        self.submission = submission
        self.order = order


def hash_guest_access_token(raw_token):
    return hashlib.sha256(str(raw_token).encode('utf-8')).hexdigest()


def verify_guest_access_token(order, provided_token):
    if not order or not order.guest_access_token_hash or not provided_token:
        return False
    expected_hash = order.guest_access_token_hash
    candidate_hash = hash_guest_access_token(str(provided_token).strip())
    return hmac.compare_digest(expected_hash, candidate_hash)


def authorize_order_access(order, *, customer=None, guest_token=''):
    """Verify either authenticated customer ownership or unguessable guest token."""
    if order.customer_id is not None:
        if customer is None or order.customer_id != customer.id:
            raise PermissionDenied('You do not have permission to access this order.')
        return

    if not verify_guest_access_token(order, guest_token):
        raise PermissionDenied('Valid order access credentials are required.')


def is_order_payment_expired(order, *, at_time=None):
    if order.payment_method not in (
        Order.PaymentMethod.RAZORPAY,
        Order.PaymentMethod.UPI_QR,
    ):
        return False
    if order.payment_status == Order.PaymentStatus.PAID:
        return False
    if not order.payment_expires_at:
        return False
    now = at_time or timezone.now()
    return now >= order.payment_expires_at


def _sanitize_failure_text(raw_text, *, max_length=255):
    cleaned = ' '.join(str(raw_text or '').split())
    return cleaned[:max_length]


def _order_amount_paise(order):
    return int((order.total * Decimal('100')).quantize(Decimal('1')))


def get_expired_unpaid_order_candidate_ids(*, at_time=None, limit=100):
    """Return ordered IDs of unpaid Razorpay/UPI QR orders past their payment window."""
    now = at_time or timezone.now()
    return list(
        Order.objects
        .filter(
            payment_method__in=[
                Order.PaymentMethod.RAZORPAY,
                Order.PaymentMethod.UPI_QR,
            ],
            order_status=Order.OrderStatus.PENDING,
            payment_status__in=[
                Order.PaymentStatus.PENDING,
                Order.PaymentStatus.FAILED,
            ],
            payment_expires_at__isnull=False,
            payment_expires_at__lte=now,
        )
        .exclude(
            payment_attempts__status__in=[
                PaymentAttempt.Status.CAPTURED,
                PaymentAttempt.Status.AUTHORIZED,
                PaymentAttempt.Status.UNKNOWN,
                PaymentAttempt.Status.NEEDS_RECOVERY,
                PaymentAttempt.Status.RECOVERY_RESOLVED,
            ]
        )
        .exclude(
            manual_upi_payments__status__in=[
                ManualUPIPayment.Status.PENDING_VERIFICATION,
                ManualUPIPayment.Status.VERIFIED,
                ManualUPIPayment.Status.NEEDS_RECOVERY,
                ManualUPIPayment.Status.RECOVERY_RESOLVED,
            ]
        )
        .order_by('id')
        .values_list('id', flat=True)[:limit]
    )


def evaluate_unpaid_order_expiry(order_or_id, *, at_time=None):
    """Read-only eligibility evaluation for --dry-run reporting without locking or mutating."""
    order_id = order_or_id.pk if isinstance(order_or_id, Order) else int(order_or_id)
    now = at_time or timezone.now()
    order = (
        Order.objects
        .prefetch_related('payment_attempts', 'manual_upi_payments')
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        return ('skipped', 'order_missing')
    if order.payment_method not in (Order.PaymentMethod.RAZORPAY, Order.PaymentMethod.UPI_QR):
        return ('skipped', f'unsupported_payment_method:{order.payment_method}')
    if order.order_status != Order.OrderStatus.PENDING:
        return ('skipped', f'order_status:{order.order_status}')
    if order.payment_status not in (Order.PaymentStatus.PENDING, Order.PaymentStatus.FAILED):
        return ('skipped', f'payment_status:{order.payment_status}')
    if not order.payment_expires_at or now < order.payment_expires_at:
        return ('skipped', 'deadline_not_elapsed')
    if any(
        a.status in (
            PaymentAttempt.Status.CAPTURED,
            PaymentAttempt.Status.AUTHORIZED,
            PaymentAttempt.Status.UNKNOWN,
            PaymentAttempt.Status.NEEDS_RECOVERY,
            PaymentAttempt.Status.RECOVERY_RESOLVED,
        )
        for a in order.payment_attempts.all()
    ):
        return ('skipped', 'active_or_recovered_payment_attempt')
    if any(
        u.status in (
            ManualUPIPayment.Status.PENDING_VERIFICATION,
            ManualUPIPayment.Status.VERIFIED,
            ManualUPIPayment.Status.NEEDS_RECOVERY,
            ManualUPIPayment.Status.RECOVERY_RESOLVED,
        )
        for u in order.manual_upi_payments.all()
    ):
        return ('skipped', 'upi_pending_or_verified_or_recovery')
    return ('would_expire', 'eligible')


def expire_unpaid_order_with_outcome(
    order_or_id,
    *,
    reason=None,
    at_time=None,
    skip_locked=False,
    require_past_deadline=False,
):
    """
    Atomically lock Order -> child payments -> Inventory, expire an eligible unpaid
    online order, release its reserved stock at most once, and return 'expired' or 'skipped'.
    """
    order_id = order_or_id.pk if isinstance(order_or_id, Order) else int(order_or_id)
    now = at_time or timezone.now()
    cancel_note = (
        reason
        or 'Order cancelled automatically because the online payment window expired.'
    )

    with transaction.atomic():
        qs = Order.objects.select_for_update(skip_locked=skip_locked)
        locked_order = qs.filter(pk=order_id).first()
        if locked_order is None:
            return 'skipped'

        if locked_order.payment_method not in (
            Order.PaymentMethod.RAZORPAY,
            Order.PaymentMethod.UPI_QR,
        ):
            return 'skipped'

        if locked_order.order_status != Order.OrderStatus.PENDING:
            return 'skipped'

        if locked_order.payment_status not in (
            Order.PaymentStatus.PENDING,
            Order.PaymentStatus.FAILED,
        ):
            return 'skipped'

        if require_past_deadline:
            if not locked_order.payment_expires_at or now < locked_order.payment_expires_at:
                return 'skipped'

        attempts = list(
            PaymentAttempt.objects
            .select_for_update()
            .filter(order=locked_order)
            .order_by('id')
        )
        if any(
            a.status in (
                PaymentAttempt.Status.CAPTURED,
                PaymentAttempt.Status.AUTHORIZED,
                PaymentAttempt.Status.UNKNOWN,
                PaymentAttempt.Status.NEEDS_RECOVERY,
                PaymentAttempt.Status.RECOVERY_RESOLVED,
            )
            for a in attempts
        ):
            return 'skipped'

        upi_subs = list(
            ManualUPIPayment.objects
            .select_for_update()
            .filter(order=locked_order)
            .order_by('id')
        )
        if any(
            u.status in (
                ManualUPIPayment.Status.PENDING_VERIFICATION,
                ManualUPIPayment.Status.VERIFIED,
                ManualUPIPayment.Status.NEEDS_RECOVERY,
                ManualUPIPayment.Status.RECOVERY_RESOLVED,
            )
            for u in upi_subs
        ):
            return 'skipped'

        transition_order_status(
            locked_order,
            Order.OrderStatus.CANCELLED,
            changed_by=None,
            note=cancel_note,
            is_customer_visible=True,
            is_auto_expired=True,
            cancellation_reason=cancel_note,
        )

        if isinstance(order_or_id, Order):
            order_or_id.order_status = locked_order.order_status
            order_or_id.stock_state = locked_order.stock_state
            order_or_id.cancelled_at = locked_order.cancelled_at
            order_or_id.expired_at = locked_order.expired_at
            order_or_id.cancellation_reason = locked_order.cancellation_reason
            order_or_id.updated_at = locked_order.updated_at

        return 'expired'


def expire_unpaid_order(order, *, reason=None):
    """Cancel an expired unpaid online order and release its reserved stock once."""
    return (
        expire_unpaid_order_with_outcome(
            order,
            reason=reason,
            skip_locked=False,
            require_past_deadline=False,
        )
        == 'expired'
    )


_SAFE_GATEWAY_ID_PATTERN = re.compile(r'^[A-Za-z0-9_]{3,100}$')
_RAZORPAY_REFUND_ID_PATTERN = re.compile(r'^rfnd_[A-Za-z0-9]{6,64}$')

ALLOWED_PAYMENT_ATTEMPT_TRANSITIONS = {
    PaymentAttempt.Status.CREATED: {
        PaymentAttempt.Status.CREATED,
        PaymentAttempt.Status.UNKNOWN,
        PaymentAttempt.Status.AUTHORIZED,
        PaymentAttempt.Status.CAPTURED,
        PaymentAttempt.Status.FAILED,
        PaymentAttempt.Status.EXPIRED,
        PaymentAttempt.Status.NEEDS_RECOVERY,
    },
    PaymentAttempt.Status.UNKNOWN: {
        PaymentAttempt.Status.AUTHORIZED,
        PaymentAttempt.Status.CAPTURED,
        PaymentAttempt.Status.FAILED,
        PaymentAttempt.Status.EXPIRED,
        PaymentAttempt.Status.NEEDS_RECOVERY,
    },
    PaymentAttempt.Status.AUTHORIZED: {
        PaymentAttempt.Status.CAPTURED,
        PaymentAttempt.Status.FAILED,
        PaymentAttempt.Status.EXPIRED,
        PaymentAttempt.Status.UNKNOWN,
        PaymentAttempt.Status.NEEDS_RECOVERY,
    },
    PaymentAttempt.Status.FAILED: {
        PaymentAttempt.Status.AUTHORIZED,
        PaymentAttempt.Status.CAPTURED,
        PaymentAttempt.Status.FAILED,
        PaymentAttempt.Status.EXPIRED,
        PaymentAttempt.Status.UNKNOWN,
        PaymentAttempt.Status.NEEDS_RECOVERY,
    },
    PaymentAttempt.Status.EXPIRED: {
        PaymentAttempt.Status.NEEDS_RECOVERY,
    },
    PaymentAttempt.Status.NEEDS_RECOVERY: {
        PaymentAttempt.Status.RECOVERY_RESOLVED,
    },
    PaymentAttempt.Status.CAPTURED: set(),
    PaymentAttempt.Status.RECOVERY_RESOLVED: set(),
}


def validate_payment_attempt_transition(current_status, target_status):
    """Enforce centralized monotonic payment-attempt state transition rules."""
    if current_status == target_status and current_status in (
        PaymentAttempt.Status.CREATED,
        PaymentAttempt.Status.UNKNOWN,
        PaymentAttempt.Status.FAILED,
        PaymentAttempt.Status.AUTHORIZED,
        PaymentAttempt.Status.EXPIRED,
    ):
        return
    allowed = ALLOWED_PAYMENT_ATTEMPT_TRANSITIONS.get(current_status, set())
    if target_status not in allowed:
        raise PaymentStateError(
            f'Invalid payment transition from "{current_status}" to "{target_status}".',
            status_code=409,
            code='invalid_payment_transition',
        )


def _sanitize_provider_metadata(payload):
    """Store only non-sensitive provider fields cleanly; never persist secrets, cards, or CVVs."""
    if not isinstance(payload, dict):
        return {}
    allowed_keys = (
        'id',
        'order_id',
        'status',
        'amount',
        'currency',
        'method',
        'error_code',
        'error_description',
        'phase',
        'error_type',
        'timestamp',
        'attempts',
    )
    sanitized = {}
    for key in allowed_keys:
        if key in payload and payload[key] not in (None, ''):
            val = payload[key]
            if isinstance(val, (int, float, bool)):
                sanitized[key] = val
            else:
                sanitized[key] = _sanitize_failure_text(str(val), max_length=200)
    return sanitized


def _record_attempt_audit(
    *,
    attempt,
    order,
    action,
    previous_status,
    new_status,
    gateway_payment_id='',
    actor=None,
    note='',
    refund_reference='',
    refund_amount=None,
    refund_confirmed_at=None,
):
    return PaymentAttemptAuditLog.objects.create(
        payment_attempt=attempt,
        order=order,
        action=action,
        previous_status=previous_status,
        new_status=new_status,
        gateway_payment_id=gateway_payment_id or attempt.gateway_payment_id or '',
        amount=attempt.amount,
        refund_reference=refund_reference,
        refund_amount=refund_amount,
        refund_confirmed_at=refund_confirmed_at,
        actor=actor,
        note=_sanitize_failure_text(note, max_length=500),
    )


def _mark_payment_captured(
    order,
    attempt,
    *,
    gateway_payment_id,
    verified_via,
    provider_metadata=None,
):
    validate_payment_attempt_transition(attempt.status, PaymentAttempt.Status.CAPTURED)
    prev_status = attempt.status
    now = timezone.now()
    attempt.gateway_payment_id = gateway_payment_id
    attempt.status = PaymentAttempt.Status.CAPTURED
    attempt.failure_code = ''
    attempt.failure_reason = ''
    attempt.unknown_reason = ''
    attempt.operation_token = ''
    attempt.verification_token = ''
    attempt.verified_via = verified_via
    attempt.verified_at = now
    if provider_metadata:
        attempt.provider_response_metadata = {
            **(attempt.provider_response_metadata or {}),
            **provider_metadata,
        }
    attempt.save(
        update_fields=[
            'gateway_payment_id',
            'status',
            'failure_code',
            'failure_reason',
            'unknown_reason',
            'operation_token',
            'verification_token',
            'verified_via',
            'verified_at',
            'provider_response_metadata',
            'updated_at',
        ]
    )
    _record_attempt_audit(
        attempt=attempt,
        order=order,
        action=PaymentAttemptAuditLog.Action.PAYMENT_CAPTURED,
        previous_status=prev_status,
        new_status=PaymentAttempt.Status.CAPTURED,
        gateway_payment_id=gateway_payment_id,
        note=f'Payment captured and verified via {verified_via}.',
    )

    if order.payment_status != Order.PaymentStatus.PAID:
        order.payment_status = Order.PaymentStatus.PAID
        order.save(update_fields=['payment_status', 'updated_at'])
        notify_payment_captured(order)
        queue_order_email_notifications(
            order,
            event='payment_captured',
        )


def _mark_attempt_needs_recovery(
    order,
    attempt,
    *,
    gateway_payment_id,
    verified_via,
    provider_metadata=None,
):
    if attempt.status in (
        PaymentAttempt.Status.NEEDS_RECOVERY,
        PaymentAttempt.Status.RECOVERY_RESOLVED,
    ):
        return False

    validate_payment_attempt_transition(attempt.status, PaymentAttempt.Status.NEEDS_RECOVERY)

    # If the order passed its deadline before the scheduled cleanup ran, close the order and release stock once first
    if (
        order.order_status != Order.OrderStatus.CANCELLED
        and is_order_payment_expired(order)
    ):
        order, _ = transition_order_status(
            order,
            Order.OrderStatus.CANCELLED,
            changed_by=None,
            note='Order cancelled automatically because the online payment window expired.',
            is_customer_visible=True,
            is_auto_expired=True,
        )

    prev_status = attempt.status
    attempt.gateway_payment_id = gateway_payment_id
    attempt.status = PaymentAttempt.Status.NEEDS_RECOVERY
    attempt.failure_code = 'CAPTURED_AFTER_EXPIRY'
    attempt.failure_reason = (
        'Payment captured by gateway after order expired or was cancelled. '
        'Manual refund or fulfillment recovery required.'
    )
    attempt.unknown_reason = ''
    attempt.operation_token = ''
    attempt.verification_token = ''
    attempt.verified_via = verified_via
    attempt.verified_at = timezone.now()
    if provider_metadata:
        attempt.provider_response_metadata = {
            **(attempt.provider_response_metadata or {}),
            **provider_metadata,
        }
    attempt.save(
        update_fields=[
            'gateway_payment_id',
            'status',
            'failure_code',
            'failure_reason',
            'unknown_reason',
            'operation_token',
            'verification_token',
            'verified_via',
            'verified_at',
            'provider_response_metadata',
            'updated_at',
        ]
    )
    _record_attempt_audit(
        attempt=attempt,
        order=order,
        action=PaymentAttemptAuditLog.Action.RECOVERY_FLAGGED,
        previous_status=prev_status,
        new_status=PaymentAttempt.Status.NEEDS_RECOVERY,
        gateway_payment_id=gateway_payment_id,
        note=(
            f'Late gateway payment ({verified_via}) arrived after order '
            'expiry/cancellation; flagged for manual reconciliation.'
        ),
    )
    OrderStatusHistory.objects.create(
        order=order,
        previous_status=order.order_status,
        new_status=order.order_status,
        changed_by=None,
        note=(
            f'Payment {attempt.reference} ({gateway_payment_id}) captured after '
            'order expiry/cancellation; flagged for manual recovery.'
        ),
        is_customer_visible=False,
    )
    notify_late_payment_reconciliation(order, source_key=f'rzp:{attempt.id}')
    queue_order_email_notifications(
        order,
        event='late_payment_reconciliation',
        entity_suffix=f':att:{attempt.id}',
        extra_rows=[
            ('Payment Gateway', 'Razorpay'),
            ('Attempt Reference', attempt.reference),
            ('Gateway Payment ID', gateway_payment_id),
            ('Amount Captured', f'Rs. {attempt.amount:.2f}'),
            ('Reconciliation Note', f'Captured via {verified_via} AFTER order expired/cancelled.'),
        ],
    )
    return True


def _mark_attempt_outcome_unknown(
    order,
    attempt,
    *,
    reason,
    phase,
    gateway_payment_id='',
    provider_metadata=None,
):
    """Persist ambiguous/timeout gateway outcomes safely without confirming or failing order."""
    if attempt.status in (
        PaymentAttempt.Status.CAPTURED,
        PaymentAttempt.Status.NEEDS_RECOVERY,
        PaymentAttempt.Status.RECOVERY_RESOLVED,
    ):
        return False

    prev_status = attempt.status
    validate_payment_attempt_transition(prev_status, PaymentAttempt.Status.UNKNOWN)
    now = timezone.now()
    safe_reason = _sanitize_failure_text(
        reason or 'Gateway HTTP request timed out before returning a conclusive outcome.',
        max_length=500,
    )

    if (
        gateway_payment_id
        and not attempt.gateway_payment_id
        and not PaymentAttempt.objects.filter(gateway_payment_id=gateway_payment_id)
        .exclude(pk=attempt.pk)
        .exists()
    ):
        attempt.gateway_payment_id = gateway_payment_id

    attempt.status = PaymentAttempt.Status.UNKNOWN
    attempt.failure_code = 'PROVIDER_TIMEOUT'
    attempt.failure_reason = safe_reason[:255]
    attempt.unknown_reason = safe_reason
    attempt.unknown_since = attempt.unknown_since or now
    attempt.operation_token = ''
    attempt.verification_token = ''
    attempt.provider_response_metadata = {
        **(attempt.provider_response_metadata or {}),
        **(_sanitize_provider_metadata({'phase': phase, 'error_type': 'timeout', 'timestamp': now.isoformat()})),
        **(provider_metadata or {}),
    }
    attempt.save(
        update_fields=[
            'gateway_payment_id',
            'status',
            'failure_code',
            'failure_reason',
            'unknown_reason',
            'unknown_since',
            'operation_token',
            'verification_token',
            'provider_response_metadata',
            'updated_at',
        ]
    )
    _record_attempt_audit(
        attempt=attempt,
        order=order,
        action=PaymentAttemptAuditLog.Action.OUTCOME_UNKNOWN,
        previous_status=prev_status,
        new_status=PaymentAttempt.Status.UNKNOWN,
        gateway_payment_id=attempt.gateway_payment_id or gateway_payment_id,
        note=f'[{phase}] {safe_reason}',
    )
    notify_payment_outcome_unknown(order, attempt)
    queue_order_email_notifications(
        order,
        event='payment_outcome_unknown',
        entity_suffix=f':unk:{attempt.id}',
        extra_rows=[
            ('Payment Gateway', 'Razorpay'),
            ('Attempt Reference', attempt.reference),
            ('Gateway Order ID', attempt.gateway_order_id or 'Pending creation'),
            ('Gateway Payment ID', attempt.gateway_payment_id or gateway_payment_id or 'Unknown'),
            ('Timeout Phase', phase),
        ],
    )
    return True


def _get_lease_seconds():
    return max(5, int(getattr(settings, 'PAYMENT_OPERATION_LEASE_SECONDS', 30) or 30))


def initiate_payment_for_order(order, *, gateway_name='razorpay'):
    """
    Two-phase Razorpay payment initiation:
    Phase A locks Order -> PaymentAttempt briefly to validate & reserve attempt token, then commits.
    Phase B calls Razorpay outside any DB transaction/locks.
    Phase C locks Order -> PaymentAttempt briefly to persist result safely with stale-token guard.
    """
    gateway = get_payment_gateway(gateway_name, require_api_keys=True)
    should_expire = False
    post_commit_error = None
    attempt_id = None
    op_token = None
    attempt_reference = None
    expected_paise = None
    currency = getattr(settings, 'RAZORPAY_CURRENCY', 'INR')
    order_number = None
    now = timezone.now()
    lease_cutoff = now - timedelta(seconds=_get_lease_seconds())

    # Phase A: Short preparation transaction (strict lock order: Order -> PaymentAttempt)
    try:
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)

            if locked_order.payment_method != Order.PaymentMethod.RAZORPAY:
                raise PaymentStateError(
                    'Online Razorpay checkout is only available for orders using Razorpay.',
                    status_code=400,
                    code='invalid_payment_method',
                )

            attempts = list(
                PaymentAttempt.objects
                .select_for_update()
                .filter(order=locked_order, gateway=gateway.gateway_name)
                .order_by('id')
            )

            if (
                locked_order.payment_status == Order.PaymentStatus.PAID
                or any(a.status == PaymentAttempt.Status.CAPTURED for a in attempts)
            ):
                raise PaymentStateError(
                    'This order has already been paid.',
                    status_code=409,
                    code='already_paid',
                )

            if locked_order.order_status == Order.OrderStatus.CANCELLED:
                raise PaymentStateError(
                    'This order has been cancelled and cannot accept payments.',
                    status_code=400,
                    code='order_cancelled',
                )

            if is_order_payment_expired(locked_order, at_time=now):
                should_expire = True
            else:
                if any(
                    a.status in (
                        PaymentAttempt.Status.NEEDS_RECOVERY,
                        PaymentAttempt.Status.RECOVERY_RESOLVED,
                    )
                    for a in attempts
                ):
                    raise PaymentStateError(
                        'This order has a payment under manual reconciliation.',
                        status_code=409,
                        code='payment_reconciliation_active',
                    )

                if any(a.status == PaymentAttempt.Status.UNKNOWN for a in attempts):
                    post_commit_error = PaymentStateError(
                        'Previous payment confirmation with Razorpay is still pending outcome verification. '
                        'Please check order status before creating another payment.',
                        status_code=409,
                        code='payment_outcome_unknown',
                    )
                elif any(a.status == PaymentAttempt.Status.AUTHORIZED for a in attempts):
                    post_commit_error = PaymentStateError(
                        'An online payment is already authorized for this order and awaiting confirmation. '
                        'Please refresh your order status.',
                        status_code=409,
                        code='payment_authorized',
                    )
                else:
                    expected_paise = _order_amount_paise(locked_order)
                    if expected_paise <= 0:
                        raise PaymentStateError(
                            'Order payable amount must be greater than zero.',
                            status_code=400,
                            code='invalid_amount',
                        )

                    active_created = next(
                        (a for a in attempts if a.status == PaymentAttempt.Status.CREATED),
                        None,
                    )
                    if active_created is not None:
                        if (
                            active_created.gateway_order_id
                            and active_created.amount_paise == expected_paise
                            and active_created.currency == currency
                        ):
                            return active_created, False, locked_order, gateway.key_id

                        if not active_created.gateway_order_id:
                            if (
                                active_created.operation_token
                                and active_created.operation_started_at
                                and active_created.operation_started_at >= lease_cutoff
                            ):
                                raise PaymentStateError(
                                    'A payment initiation request is already in progress for this order. '
                                    'Please wait a few seconds and refresh.',
                                    status_code=409,
                                    code='payment_creation_in_progress',
                                )

                            # Previous worker died mid-HTTP past lease window: persist UNKNOWN and block duplicate blind creation
                            _mark_attempt_outcome_unknown(
                                locked_order,
                                active_created,
                                reason='Previous Razorpay order creation did not complete within the safety window.',
                                phase='create_order_lease_expired',
                            )
                            post_commit_error = PaymentStateError(
                                'Previous payment request outcome is uncertain. Please check order status or contact support.',
                                status_code=409,
                                code='payment_outcome_unknown',
                            )
                        else:
                            # Legacy amount/currency mismatch on uncaptured attempt: expire before creating replacement
                            prev_st = active_created.status
                            validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.EXPIRED)
                            active_created.status = PaymentAttempt.Status.EXPIRED
                            active_created.failure_reason = 'Superseded due to order total or currency adjustment.'
                            active_created.operation_token = ''
                            active_created.save(
                                update_fields=['status', 'failure_reason', 'operation_token', 'updated_at']
                            )
                            _record_attempt_audit(
                                attempt=active_created,
                                order=locked_order,
                                action=PaymentAttemptAuditLog.Action.PAYMENT_EXPIRED,
                                previous_status=prev_st,
                                new_status=PaymentAttempt.Status.EXPIRED,
                                note=active_created.failure_reason,
                            )

                    if post_commit_error is None:
                        op_token = uuid.uuid4().hex
                        attempt = PaymentAttempt.objects.create(
                            order=locked_order,
                            gateway=gateway.gateway_name,
                            amount=locked_order.total,
                            amount_paise=expected_paise,
                            currency=currency,
                            status=PaymentAttempt.Status.CREATED,
                            operation_token=op_token,
                            operation_started_at=now,
                        )
                        attempt_id = attempt.id
                        attempt_reference = attempt.reference
                        order_number = locked_order.order_number
    except IntegrityError:
        # Concurrent request inserted CREATED or UNKNOWN row simultaneously
        existing_created = (
            PaymentAttempt.objects
            .filter(
                order_id=order.pk,
                gateway=gateway.gateway_name,
                status=PaymentAttempt.Status.CREATED,
            )
            .select_related('order')
            .first()
        )
        if existing_created and existing_created.gateway_order_id:
            return existing_created, False, existing_created.order, gateway.key_id
        if PaymentAttempt.objects.filter(
            order_id=order.pk,
            gateway=gateway.gateway_name,
            status=PaymentAttempt.Status.UNKNOWN,
        ).exists():
            raise PaymentStateError(
                'Previous payment confirmation with Razorpay is still pending outcome verification.',
                status_code=409,
                code='payment_outcome_unknown',
            )
        raise PaymentStateError(
            'A concurrent payment request is currently being prepared. Please wait a moment and retry.',
            status_code=409,
            code='payment_creation_in_progress',
        )

    if should_expire:
        expire_unpaid_order(order)
        raise PaymentExpiredError(
            'Your payment window for this order has expired and reserved stock has been released. '
            'Please place a new order.'
        )

    if post_commit_error is not None:
        raise post_commit_error

    # Phase B: External HTTP call strictly OUTSIDE any database transaction or row locks!
    gw_order = None
    gw_timeout_exc = None
    gw_error_exc = None
    try:
        gw_order = gateway.create_gateway_order(
            amount_paise=expected_paise,
            currency=currency,
            receipt=attempt_reference,
            notes={
                'order_number': order_number,
                'attempt_reference': attempt_reference,
            },
        )
    except PaymentGatewayTimeoutError as exc:
        gw_timeout_exc = exc
    except PaymentGatewayError as exc:
        gw_error_exc = exc

    # Phase C: Short persistence transaction (Order -> PaymentAttempt) with stale-token guard
    phase_c_error = None
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)

        if attempt.operation_token != op_token or attempt.status != PaymentAttempt.Status.CREATED:
            raise PaymentStateError(
                'Payment initiation state changed concurrently. Please refresh your order status.',
                status_code=409,
                code='stale_payment_operation',
            )

        if gw_timeout_exc is not None:
            _mark_attempt_outcome_unknown(
                locked_order,
                attempt,
                reason=str(gw_timeout_exc),
                phase='create_order',
            )
            phase_c_error = gw_timeout_exc
        elif gw_error_exc is not None:
            prev_status = attempt.status
            validate_payment_attempt_transition(prev_status, PaymentAttempt.Status.FAILED)
            safe_err = _sanitize_failure_text(str(gw_error_exc))
            attempt.status = PaymentAttempt.Status.FAILED
            attempt.failure_code = 'GATEWAY_CREATE_ERROR'
            attempt.failure_reason = safe_err
            attempt.operation_token = ''
            attempt.provider_response_metadata = {
                **(attempt.provider_response_metadata or {}),
                **_sanitize_provider_metadata({
                    'phase': 'create_order',
                    'error_description': safe_err,
                    'timestamp': timezone.now().isoformat(),
                }),
            }
            attempt.save(
                update_fields=[
                    'status',
                    'failure_code',
                    'failure_reason',
                    'operation_token',
                    'provider_response_metadata',
                    'updated_at',
                ]
            )
            _record_attempt_audit(
                attempt=attempt,
                order=locked_order,
                action=PaymentAttemptAuditLog.Action.PAYMENT_FAILED,
                previous_status=prev_status,
                new_status=PaymentAttempt.Status.FAILED,
                note=safe_err,
            )
            phase_c_error = gw_error_exc
        else:
            gw_order_id = str((gw_order or {}).get('id') or '').strip()
            gw_amount = (gw_order or {}).get('amount')
            gw_currency = str((gw_order or {}).get('currency') or currency).upper()

            invalid_reason = ''
            if not gw_order_id or not _SAFE_GATEWAY_ID_PATTERN.fullmatch(gw_order_id):
                invalid_reason = 'Razorpay did not return a valid gateway order ID.'
            else:
                try:
                    parsed_gw_amount = int(gw_amount) if gw_amount is not None else expected_paise
                except (TypeError, ValueError):
                    parsed_gw_amount = -1
                if parsed_gw_amount != expected_paise or gw_currency != currency:
                    invalid_reason = 'Gateway order amount or currency mismatch.'

            if invalid_reason:
                prev_status = attempt.status
                validate_payment_attempt_transition(prev_status, PaymentAttempt.Status.FAILED)
                attempt.status = PaymentAttempt.Status.FAILED
                attempt.failure_code = 'INVALID_GATEWAY_ORDER'
                attempt.failure_reason = invalid_reason
                attempt.operation_token = ''
                attempt.provider_response_metadata = {
                    **(attempt.provider_response_metadata or {}),
                    **_sanitize_provider_metadata(gw_order),
                }
                attempt.save(
                    update_fields=[
                        'status',
                        'failure_code',
                        'failure_reason',
                        'operation_token',
                        'provider_response_metadata',
                        'updated_at',
                    ]
                )
                _record_attempt_audit(
                    attempt=attempt,
                    order=locked_order,
                    action=PaymentAttemptAuditLog.Action.PAYMENT_FAILED,
                    previous_status=prev_status,
                    new_status=PaymentAttempt.Status.FAILED,
                    note=invalid_reason,
                )
                phase_c_error = PaymentGatewayError(invalid_reason)
            elif (
                locked_order.order_status == Order.OrderStatus.CANCELLED
                or is_order_payment_expired(locked_order)
            ):
                if (
                    locked_order.order_status != Order.OrderStatus.CANCELLED
                    and is_order_payment_expired(locked_order)
                ):
                    locked_order, _ = transition_order_status(
                        locked_order,
                        Order.OrderStatus.CANCELLED,
                        changed_by=None,
                        note='Order expired while gateway order was being created; reserved stock released.',
                        is_customer_visible=True,
                        is_auto_expired=True,
                    )
                prev_status = attempt.status
                validate_payment_attempt_transition(prev_status, PaymentAttempt.Status.EXPIRED)
                attempt.gateway_order_id = gw_order_id
                attempt.status = PaymentAttempt.Status.EXPIRED
                attempt.failure_reason = 'Order was cancelled or expired before checkout opened.'
                attempt.operation_token = ''
                attempt.provider_response_metadata = {
                    **(attempt.provider_response_metadata or {}),
                    **_sanitize_provider_metadata(gw_order),
                }
                attempt.save(
                    update_fields=[
                        'gateway_order_id',
                        'status',
                        'failure_reason',
                        'operation_token',
                        'provider_response_metadata',
                        'updated_at',
                    ]
                )
                _record_attempt_audit(
                    attempt=attempt,
                    order=locked_order,
                    action=PaymentAttemptAuditLog.Action.PAYMENT_EXPIRED,
                    previous_status=prev_status,
                    new_status=PaymentAttempt.Status.EXPIRED,
                    note=attempt.failure_reason,
                )
                phase_c_error = PaymentExpiredError(
                    'This order was cancelled or expired before online payment started.'
                )
            else:
                attempt.gateway_order_id = gw_order_id
                attempt.operation_token = ''
                attempt.provider_response_metadata = {
                    **(attempt.provider_response_metadata or {}),
                    **_sanitize_provider_metadata(gw_order),
                }
                attempt.save(
                    update_fields=[
                        'gateway_order_id',
                        'operation_token',
                        'provider_response_metadata',
                        'updated_at',
                    ]
                )
                if locked_order.payment_status == Order.PaymentStatus.FAILED:
                    locked_order.payment_status = Order.PaymentStatus.PENDING
                    locked_order.save(update_fields=['payment_status', 'updated_at'])
                _record_attempt_audit(
                    attempt=attempt,
                    order=locked_order,
                    action=PaymentAttemptAuditLog.Action.GATEWAY_ORDER_CREATED,
                    previous_status=PaymentAttempt.Status.CREATED,
                    new_status=PaymentAttempt.Status.CREATED,
                    note=f'Razorpay order {gw_order_id} prepared safely outside DB locks.',
                )
                return attempt, True, locked_order, gateway.key_id

    raise phase_c_error


def verify_and_complete_payment(
    order,
    *,
    gateway_order_id,
    gateway_payment_id,
    signature,
    source='checkout_verify',
):
    """
    Three-phase Razorpay payment verification:
    Phase A locks Order -> PaymentAttempt briefly, validates HMAC signature & eligibility, sets lease token.
    Phase B calls Razorpay fetch_payment strictly OUTSIDE any database transaction or row locks.
    Phase C locks Order -> PaymentAttempt briefly and applies authoritative state transitions safely.
    """
    gateway = get_payment_gateway('razorpay', require_api_keys=True)
    now = timezone.now()
    lease_cutoff = now - timedelta(seconds=_get_lease_seconds())
    ver_token = uuid.uuid4().hex
    attempt_id = None
    expected_paise = None
    expected_currency = None
    pre_existing_expired_msg = None

    # Phase A: Short preparation transaction
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        attempt = (
            PaymentAttempt.objects
            .select_for_update()
            .filter(
                order=locked_order,
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                gateway_order_id=gateway_order_id,
            )
            .first()
        )
        if attempt is None:
            raise PaymentStateError(
                'No matching payment attempt was found for this order.',
                status_code=400,
                code='attempt_not_found',
            )

        # Verify HMAC signature BEFORE hitting any remote endpoint
        if not gateway.verify_checkout_signature(
            gateway_order_id=attempt.gateway_order_id,
            gateway_payment_id=gateway_payment_id,
            signature=signature,
        ):
            raise SignatureVerificationError(
                'Payment signature verification failed.'
            )

        # Idempotent replay guard for already verified payment
        if (
            attempt.status == PaymentAttempt.Status.CAPTURED
            and attempt.gateway_payment_id == gateway_payment_id
            and locked_order.payment_status == Order.PaymentStatus.PAID
        ):
            return {
                'verified': True,
                'captured': True,
                'idempotent': True,
                'attempt': attempt,
                'order': locked_order,
            }

        if (
            locked_order.payment_status == Order.PaymentStatus.PAID
            or attempt.status == PaymentAttempt.Status.CAPTURED
        ):
            raise PaymentStateError(
                'This order is already paid via a different transaction.',
                status_code=409,
                code='already_paid_conflict',
            )

        if PaymentAttempt.objects.filter(
            gateway_payment_id=gateway_payment_id
        ).exclude(pk=attempt.pk).exists():
            raise PaymentStateError(
                'This payment ID is already associated with another payment attempt.',
                status_code=409,
                code='payment_replay_rejected',
            )

        if attempt.status in (
            PaymentAttempt.Status.NEEDS_RECOVERY,
            PaymentAttempt.Status.RECOVERY_RESOLVED,
        ):
            pre_existing_expired_msg = (
                'This order expired or was cancelled before payment completed. '
                'Your payment reference is already flagged for reconciliation.'
            )
        else:
            if (
                attempt.verification_token
                and attempt.verification_started_at
                and attempt.verification_started_at >= lease_cutoff
            ):
                raise PaymentStateError(
                    'Payment verification is already in progress for this transaction. '
                    'Please wait a few seconds and refresh.',
                    status_code=409,
                    code='verification_in_progress',
                )

            attempt.verification_token = ver_token
            attempt.verification_started_at = now
            attempt.save(update_fields=['verification_token', 'verification_started_at', 'updated_at'])
            attempt_id = attempt.id
            expected_paise = attempt.amount_paise
            expected_currency = attempt.currency.upper()

    if pre_existing_expired_msg:
        raise PaymentExpiredError(pre_existing_expired_msg)

    # Phase B: Fetch remote gateway payment state outside ANY transaction/row locks!
    payment_info = None
    fetch_timeout_exc = None
    fetch_error_exc = None
    try:
        payment_info = gateway.fetch_payment(gateway_payment_id)
    except PaymentGatewayTimeoutError as exc:
        fetch_timeout_exc = exc
    except PaymentGatewayError as exc:
        fetch_error_exc = exc

    # Phase C: Short atomic persistence (strict lock order: Order -> PaymentAttempt)
    post_commit_exc = None
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)

        # Authoritative precedence guard: never overwrite or downgrade already-captured or reconciled state
        if (
            attempt.status == PaymentAttempt.Status.CAPTURED
            and locked_order.payment_status == Order.PaymentStatus.PAID
        ):
            if attempt.gateway_payment_id == gateway_payment_id:
                if attempt.verification_token == ver_token:
                    attempt.verification_token = ''
                    attempt.save(update_fields=['verification_token', 'updated_at'])
                return {
                    'verified': True,
                    'captured': True,
                    'idempotent': True,
                    'attempt': attempt,
                    'order': locked_order,
                }
            post_commit_exc = PaymentStateError(
                'This order is already paid via a different transaction.',
                status_code=409,
                code='already_paid_conflict',
            )
        elif attempt.status in (
            PaymentAttempt.Status.NEEDS_RECOVERY,
            PaymentAttempt.Status.RECOVERY_RESOLVED,
        ):
            if attempt.verification_token == ver_token:
                attempt.verification_token = ''
                attempt.save(update_fields=['verification_token', 'updated_at'])
            post_commit_exc = PaymentExpiredError(
                'This order expired or was cancelled before payment completed. '
                'Your payment reference is flagged for manual reconciliation.'
            )
        elif attempt.verification_token and attempt.verification_token != ver_token:
            post_commit_exc = PaymentStateError(
                'A newer verification check superseded this request. Please refresh order status.',
                status_code=409,
                code='verification_superseded',
            )
        elif fetch_timeout_exc is not None:
            if attempt.status == PaymentAttempt.Status.EXPIRED:
                attempt.verification_token = ''
                attempt.provider_response_metadata = {
                    **(attempt.provider_response_metadata or {}),
                    **_sanitize_provider_metadata({
                        'phase': source,
                        'error_type': 'timeout_on_expired_attempt',
                        'timestamp': timezone.now().isoformat(),
                    }),
                }
                attempt.save(update_fields=['verification_token', 'provider_response_metadata', 'updated_at'])
                _record_attempt_audit(
                    attempt=attempt,
                    order=locked_order,
                    action=PaymentAttemptAuditLog.Action.OUTCOME_UNKNOWN,
                    previous_status=attempt.status,
                    new_status=attempt.status,
                    gateway_payment_id=gateway_payment_id,
                    note=f'Verify timed out after attempt already expired: {fetch_timeout_exc}',
                )
            else:
                _mark_attempt_outcome_unknown(
                    locked_order,
                    attempt,
                    reason=str(fetch_timeout_exc),
                    phase=source,
                    gateway_payment_id=gateway_payment_id,
                )
            post_commit_exc = fetch_timeout_exc
        elif fetch_error_exc is not None:
            if attempt.verification_token == ver_token:
                attempt.verification_token = ''
                attempt.save(update_fields=['verification_token', 'updated_at'])
            post_commit_exc = fetch_error_exc
        else:
            attempt.verification_token = ''
            fetched_id = str((payment_info or {}).get('id') or '').strip()
            fetched_order_id = str((payment_info or {}).get('order_id') or '').strip()
            fetched_amount = (payment_info or {}).get('amount')
            fetched_currency = str((payment_info or {}).get('currency') or '').upper()
            fetched_status = str((payment_info or {}).get('status') or '').lower()
            safe_meta = _sanitize_provider_metadata({**(payment_info or {}), 'phase': source})

            if fetched_id != gateway_payment_id or fetched_order_id != attempt.gateway_order_id:
                attempt.provider_response_metadata = {**(attempt.provider_response_metadata or {}), **safe_meta}
                attempt.save(update_fields=['verification_token', 'provider_response_metadata', 'updated_at'])
                post_commit_exc = PaymentStateError(
                    'Gateway payment details do not match this order.',
                    status_code=400,
                    code='payment_order_mismatch',
                )
            else:
                try:
                    fetched_amount_int = int(fetched_amount)
                except (TypeError, ValueError):
                    fetched_amount_int = -1

                if fetched_amount_int != expected_paise or fetched_currency != expected_currency:
                    prev_st = attempt.status
                    if attempt.status != PaymentAttempt.Status.EXPIRED:
                        validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.FAILED)
                        attempt.status = PaymentAttempt.Status.FAILED
                    attempt.failure_code = 'AMOUNT_CURRENCY_MISMATCH'
                    attempt.failure_reason = (
                        'Verified payment amount or currency did not match expected order total.'
                    )
                    attempt.provider_response_metadata = {**(attempt.provider_response_metadata or {}), **safe_meta}
                    attempt.save(
                        update_fields=[
                            'verification_token',
                            'status',
                            'failure_code',
                            'failure_reason',
                            'provider_response_metadata',
                            'updated_at',
                        ]
                    )
                    _record_attempt_audit(
                        attempt=attempt,
                        order=locked_order,
                        action=PaymentAttemptAuditLog.Action.PAYMENT_FAILED,
                        previous_status=prev_st,
                        new_status=attempt.status,
                        gateway_payment_id=gateway_payment_id,
                        note=attempt.failure_reason,
                    )
                    post_commit_exc = PaymentStateError(
                        'Verified payment amount or currency does not match the order total.',
                        status_code=400,
                        code='amount_mismatch',
                    )
                else:
                    order_expired_or_cancelled = (
                        locked_order.order_status == Order.OrderStatus.CANCELLED
                        or is_order_payment_expired(locked_order)
                    )
                    if order_expired_or_cancelled:
                        if fetched_status == 'captured':
                            _mark_attempt_needs_recovery(
                                locked_order,
                                attempt,
                                gateway_payment_id=gateway_payment_id,
                                verified_via=source,
                                provider_metadata=safe_meta,
                            )
                            post_commit_exc = PaymentExpiredError(
                                'This order expired or was cancelled before payment completed. '
                                'Your payment reference has been flagged for manual review.'
                            )
                        else:
                            if (
                                locked_order.order_status != Order.OrderStatus.CANCELLED
                                and is_order_payment_expired(locked_order)
                            ):
                                transition_order_status(
                                    locked_order,
                                    Order.OrderStatus.CANCELLED,
                                    changed_by=None,
                                    note='Order cancelled automatically because the online payment window expired.',
                                    is_customer_visible=True,
                                    is_auto_expired=True,
                                )
                            prev_st = attempt.status
                            validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.EXPIRED)
                            attempt.status = PaymentAttempt.Status.EXPIRED
                            attempt.failure_reason = 'Order expired or cancelled before capture.'
                            attempt.provider_response_metadata = {
                                **(attempt.provider_response_metadata or {}),
                                **safe_meta,
                            }
                            attempt.save(
                                update_fields=[
                                    'verification_token',
                                    'status',
                                    'failure_reason',
                                    'provider_response_metadata',
                                    'updated_at',
                                ]
                            )
                            if prev_st != PaymentAttempt.Status.EXPIRED:
                                _record_attempt_audit(
                                    attempt=attempt,
                                    order=locked_order,
                                    action=PaymentAttemptAuditLog.Action.PAYMENT_EXPIRED,
                                    previous_status=prev_st,
                                    new_status=PaymentAttempt.Status.EXPIRED,
                                    gateway_payment_id=gateway_payment_id,
                                    note=attempt.failure_reason,
                                )
                            post_commit_exc = PaymentExpiredError(
                                'This order has expired or been cancelled.'
                            )
                    elif fetched_status == 'captured':
                        _mark_payment_captured(
                            locked_order,
                            attempt,
                            gateway_payment_id=gateway_payment_id,
                            verified_via=source,
                            provider_metadata=safe_meta,
                        )
                        return {
                            'verified': True,
                            'captured': True,
                            'idempotent': False,
                            'attempt': attempt,
                            'order': locked_order,
                        }
                    elif fetched_status == 'authorized':
                        prev_st = attempt.status
                        validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.AUTHORIZED)
                        attempt.gateway_payment_id = gateway_payment_id
                        attempt.status = PaymentAttempt.Status.AUTHORIZED
                        attempt.failure_code = ''
                        attempt.failure_reason = ''
                        attempt.unknown_reason = ''
                        attempt.provider_response_metadata = {
                            **(attempt.provider_response_metadata or {}),
                            **safe_meta,
                        }
                        attempt.save(
                            update_fields=[
                                'verification_token',
                                'gateway_payment_id',
                                'status',
                                'failure_code',
                                'failure_reason',
                                'unknown_reason',
                                'provider_response_metadata',
                                'updated_at',
                            ]
                        )
                        if prev_st != PaymentAttempt.Status.AUTHORIZED:
                            _record_attempt_audit(
                                attempt=attempt,
                                order=locked_order,
                                action=PaymentAttemptAuditLog.Action.PAYMENT_AUTHORIZED,
                                previous_status=prev_st,
                                new_status=PaymentAttempt.Status.AUTHORIZED,
                                gateway_payment_id=gateway_payment_id,
                                note=f'Payment authorized at gateway via {source}.',
                            )
                        return {
                            'verified': True,
                            'captured': False,
                            'idempotent': False,
                            'attempt': attempt,
                            'order': locked_order,
                        }
                    else:
                        err_code = _sanitize_failure_text(
                            payment_info.get('error_code') or f'GATEWAY_{fetched_status.upper()}',
                            max_length=80,
                        )
                        err_desc = _sanitize_failure_text(
                            payment_info.get('error_description')
                            or f'Payment status returned as {fetched_status or "unsuccessful"}.'
                        )
                        prev_st = attempt.status
                        validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.FAILED)
                        attempt.gateway_payment_id = gateway_payment_id
                        attempt.status = PaymentAttempt.Status.FAILED
                        attempt.failure_code = err_code
                        attempt.failure_reason = err_desc
                        attempt.unknown_reason = ''
                        attempt.provider_response_metadata = {
                            **(attempt.provider_response_metadata or {}),
                            **safe_meta,
                        }
                        attempt.save(
                            update_fields=[
                                'verification_token',
                                'gateway_payment_id',
                                'status',
                                'failure_code',
                                'failure_reason',
                                'unknown_reason',
                                'provider_response_metadata',
                                'updated_at',
                            ]
                        )
                        if locked_order.payment_status != Order.PaymentStatus.PAID:
                            locked_order.payment_status = Order.PaymentStatus.FAILED
                            locked_order.save(update_fields=['payment_status', 'updated_at'])
                        _record_attempt_audit(
                            attempt=attempt,
                            order=locked_order,
                            action=PaymentAttemptAuditLog.Action.PAYMENT_FAILED,
                            previous_status=prev_st,
                            new_status=PaymentAttempt.Status.FAILED,
                            gateway_payment_id=gateway_payment_id,
                            note=err_desc,
                        )
                        post_commit_exc = PaymentStateError(
                            err_desc or 'Payment could not be completed.',
                            status_code=400,
                            code='payment_not_captured',
                        )

    raise post_commit_exc


def record_verified_failure(
    order,
    *,
    gateway_order_id,
    gateway_payment_id='',
    error_code='',
    error_description='',
):
    """Safely record payment failure outside DB locks without releasing reserved inventory."""
    resolved_code = _sanitize_failure_text(error_code, max_length=80)
    resolved_reason = _sanitize_failure_text(error_description)

    if not gateway_payment_id:
        return (
            PaymentAttempt.objects
            .filter(
                order=order,
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                gateway_order_id=gateway_order_id,
            )
            .first()
        )

    # Phase A: Short read check under lock before external HTTP
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        attempt = (
            PaymentAttempt.objects
            .select_for_update()
            .filter(
                order=locked_order,
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                gateway_order_id=gateway_order_id,
            )
            .first()
        )
        if (
            attempt is None
            or locked_order.payment_status in (Order.PaymentStatus.PAID, Order.PaymentStatus.REFUNDED)
            or locked_order.order_status == Order.OrderStatus.CANCELLED
            or attempt.status in (
                PaymentAttempt.Status.CAPTURED,
                PaymentAttempt.Status.EXPIRED,
                PaymentAttempt.Status.NEEDS_RECOVERY,
                PaymentAttempt.Status.RECOVERY_RESOLVED,
            )
        ):
            return attempt
        attempt_id = attempt.id
        expected_gw_order_id = attempt.gateway_order_id

    # Phase B: Fetch payment strictly outside DB transaction/locks
    try:
        gateway = get_payment_gateway('razorpay', require_api_keys=True)
        payment_info = gateway.fetch_payment(gateway_payment_id)
    except PaymentGatewayTimeoutError as exc:
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)
            if (
                attempt.status in (PaymentAttempt.Status.CREATED, PaymentAttempt.Status.AUTHORIZED)
                and locked_order.payment_status != Order.PaymentStatus.PAID
                and locked_order.order_status != Order.OrderStatus.CANCELLED
            ):
                _mark_attempt_outcome_unknown(
                    locked_order,
                    attempt,
                    reason=str(exc),
                    phase='failure_verification_timeout',
                    gateway_payment_id=gateway_payment_id,
                )
        return PaymentAttempt.objects.filter(pk=attempt_id).first()
    except (PaymentConfigurationError, PaymentGatewayError):
        return PaymentAttempt.objects.filter(pk=attempt_id).first()

    if str((payment_info or {}).get('order_id') or '') != expected_gw_order_id:
        return PaymentAttempt.objects.filter(pk=attempt_id).first()
    gw_status = str((payment_info or {}).get('status') or '').lower()
    if gw_status != 'failed':
        return PaymentAttempt.objects.filter(pk=attempt_id).first()

    resolved_code = _sanitize_failure_text(
        payment_info.get('error_code') or resolved_code,
        max_length=80,
    )
    resolved_reason = _sanitize_failure_text(
        payment_info.get('error_description') or resolved_reason
    )
    safe_meta = _sanitize_provider_metadata({**payment_info, 'phase': 'failure_callback'})

    # Phase C: Persist verified failure inside short lock (never downgrade CAPTURED/PAID)
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)
        if (
            locked_order.payment_status in (Order.PaymentStatus.PAID, Order.PaymentStatus.REFUNDED)
            or locked_order.order_status == Order.OrderStatus.CANCELLED
            or attempt.status in (
                PaymentAttempt.Status.CAPTURED,
                PaymentAttempt.Status.EXPIRED,
                PaymentAttempt.Status.NEEDS_RECOVERY,
                PaymentAttempt.Status.RECOVERY_RESOLVED,
            )
        ):
            return attempt

        prev_status = attempt.status
        validate_payment_attempt_transition(prev_status, PaymentAttempt.Status.FAILED)
        attempt.gateway_payment_id = gateway_payment_id
        attempt.status = PaymentAttempt.Status.FAILED
        attempt.failure_code = resolved_code or 'PAYMENT_FAILED'
        attempt.failure_reason = resolved_reason or 'Payment failed at gateway.'
        attempt.unknown_reason = ''
        attempt.provider_response_metadata = {**(attempt.provider_response_metadata or {}), **safe_meta}
        attempt.save(
            update_fields=[
                'gateway_payment_id',
                'status',
                'failure_code',
                'failure_reason',
                'unknown_reason',
                'provider_response_metadata',
                'updated_at',
            ]
        )
        locked_order.payment_status = Order.PaymentStatus.FAILED
        locked_order.save(update_fields=['payment_status', 'updated_at'])
        _record_attempt_audit(
            attempt=attempt,
            order=locked_order,
            action=PaymentAttemptAuditLog.Action.PAYMENT_FAILED,
            previous_status=prev_status,
            new_status=PaymentAttempt.Status.FAILED,
            gateway_payment_id=gateway_payment_id,
            note=attempt.failure_reason,
        )
        notify_payment_failed(locked_order, attempt)
        return attempt


def reconcile_unknown_payment_attempt(payment_attempt, *, admin_user=None):
    """
    Staff-initiated two-phase provider state query for UNKNOWN/AUTHORIZED gateway attempts.
    Queries Razorpay outside DB locks, then applies valid monotonic transition safely.
    """
    gateway = get_payment_gateway('razorpay', require_api_keys=True)

    # Phase A: Short lock check & read identifiers
    with transaction.atomic():
        order_id = (
            PaymentAttempt.objects
            .filter(pk=payment_attempt.pk)
            .values_list('order_id', flat=True)
            .first()
        )
        if order_id is None:
            raise PaymentStateError('Payment attempt not found.', status_code=404, code='not_found')

        locked_order = Order.objects.select_for_update().get(pk=order_id)
        attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        if attempt.status in (
            PaymentAttempt.Status.CAPTURED,
            PaymentAttempt.Status.RECOVERY_RESOLVED,
        ):
            return attempt, locked_order, 'already_final'
        if not attempt.gateway_payment_id and not attempt.gateway_order_id:
            return attempt, locked_order, 'no_gateway_identifiers'
        attempt_id = attempt.id
        gw_payment_id = attempt.gateway_payment_id
        gw_order_id = attempt.gateway_order_id
        expected_paise = attempt.amount_paise
        expected_currency = attempt.currency.upper()

    # Phase B: Query Razorpay OUTSIDE any DB locks/transaction
    fetched_payments = []
    if gw_payment_id:
        single_payment = gateway.fetch_payment(gw_payment_id)
        if isinstance(single_payment, dict):
            fetched_payments.append(single_payment)
    elif gw_order_id:
        collection = gateway.fetch_order_payments(gw_order_id)
        items = collection.get('items', []) if isinstance(collection, dict) else []
        fetched_payments = [p for p in items if isinstance(p, dict)]

    # Phase C: Persist authoritative state cleanly under Order -> PaymentAttempt lock
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order_id)
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)

        if attempt.status in (
            PaymentAttempt.Status.CAPTURED,
            PaymentAttempt.Status.RECOVERY_RESOLVED,
        ):
            return attempt, locked_order, 'already_final'

        captured_match = None
        authorized_match = None
        failed_match = None
        for p in fetched_payments:
            if gw_order_id and str(p.get('order_id') or '').strip() != gw_order_id:
                continue
            try:
                p_amt = int(p.get('amount'))
            except (TypeError, ValueError):
                p_amt = -1
            if p_amt != expected_paise or str(p.get('currency') or '').upper() != expected_currency:
                continue
            st = str(p.get('status') or '').lower()
            if st == 'captured' and captured_match is None:
                captured_match = p
            elif st == 'authorized' and authorized_match is None:
                authorized_match = p
            elif st == 'failed' and failed_match is None:
                failed_match = p

        chosen = captured_match or authorized_match or failed_match
        if chosen is None:
            _record_attempt_audit(
                attempt=attempt,
                order=locked_order,
                action=PaymentAttemptAuditLog.Action.RECOVERY_CHECKED,
                previous_status=attempt.status,
                new_status=attempt.status,
                actor=admin_user,
                note='Staff re-queried Razorpay; no matching captured/failed payment found yet.',
            )
            return attempt, locked_order, 'unresolved'

        chosen_id = str(chosen.get('id') or '').strip()
        chosen_status = str(chosen.get('status') or '').lower()
        safe_meta = _sanitize_provider_metadata({**chosen, 'phase': 'admin_reconcile'})

        if chosen_status == 'captured':
            if (
                locked_order.order_status == Order.OrderStatus.CANCELLED
                or is_order_payment_expired(locked_order)
            ):
                _mark_attempt_needs_recovery(
                    locked_order,
                    attempt,
                    gateway_payment_id=chosen_id,
                    verified_via='admin_reconcile',
                    provider_metadata=safe_meta,
                )
                return attempt, locked_order, 'needs_recovery'
            _mark_payment_captured(
                locked_order,
                attempt,
                gateway_payment_id=chosen_id,
                verified_via='admin_reconcile',
                provider_metadata=safe_meta,
            )
            return attempt, locked_order, 'captured'

        if chosen_status == 'authorized':
            prev_st = attempt.status
            validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.AUTHORIZED)
            attempt.gateway_payment_id = chosen_id
            attempt.status = PaymentAttempt.Status.AUTHORIZED
            attempt.unknown_reason = ''
            attempt.provider_response_metadata = {**(attempt.provider_response_metadata or {}), **safe_meta}
            attempt.save(
                update_fields=[
                    'gateway_payment_id',
                    'status',
                    'unknown_reason',
                    'provider_response_metadata',
                    'updated_at',
                ]
            )
            _record_attempt_audit(
                attempt=attempt,
                order=locked_order,
                action=PaymentAttemptAuditLog.Action.RECOVERY_CHECKED,
                previous_status=prev_st,
                new_status=PaymentAttempt.Status.AUTHORIZED,
                gateway_payment_id=chosen_id,
                actor=admin_user,
                note='Provider state confirmed as Authorized.',
            )
            return attempt, locked_order, 'authorized'

        # failed
        prev_st = attempt.status
        validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.FAILED)
        attempt.gateway_payment_id = chosen_id
        attempt.status = PaymentAttempt.Status.FAILED
        attempt.failure_code = _sanitize_failure_text(chosen.get('error_code') or 'PAYMENT_FAILED', max_length=80)
        attempt.failure_reason = _sanitize_failure_text(chosen.get('error_description') or 'Payment failed at gateway.')
        attempt.unknown_reason = ''
        attempt.provider_response_metadata = {**(attempt.provider_response_metadata or {}), **safe_meta}
        attempt.save(
            update_fields=[
                'gateway_payment_id',
                'status',
                'failure_code',
                'failure_reason',
                'unknown_reason',
                'provider_response_metadata',
                'updated_at',
            ]
        )
        if locked_order.order_status != Order.OrderStatus.CANCELLED and locked_order.payment_status != Order.PaymentStatus.PAID:
            locked_order.payment_status = Order.PaymentStatus.FAILED
            locked_order.save(update_fields=['payment_status', 'updated_at'])
        _record_attempt_audit(
            attempt=attempt,
            order=locked_order,
            action=PaymentAttemptAuditLog.Action.RECOVERY_CHECKED,
            previous_status=prev_st,
            new_status=PaymentAttempt.Status.FAILED,
            gateway_payment_id=chosen_id,
            actor=admin_user,
            note=attempt.failure_reason,
        )
        return attempt, locked_order, 'failed'


def process_razorpay_webhook(*, raw_body, signature, event_id_header=''):
    """Verify webhook signature, persist event outside processing lock, and apply idempotent updates."""
    gateway = get_payment_gateway('razorpay', require_api_keys=False)
    if not gateway.verify_webhook_signature(raw_body=raw_body, signature=signature):
        raise SignatureVerificationError('Invalid webhook signature.')

    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError('Invalid JSON webhook payload.') from exc

    if not isinstance(payload, dict):
        raise ValidationError('Invalid webhook payload format.')

    event_type = str(payload.get('event') or '').strip()
    if not event_type:
        raise ValidationError('Webhook event type is missing.')

    raw_payload_inner = payload.get('payload')
    if raw_payload_inner is not None and not isinstance(raw_payload_inner, dict):
        raise ValidationError('Invalid webhook payload structure.')
    payment_wrapper = (raw_payload_inner or {}).get('payment', {})
    if payment_wrapper is not None and not isinstance(payment_wrapper, dict):
        raise ValidationError('Invalid webhook payment structure.')
    payment_entity = (payment_wrapper or {}).get('entity', {})
    if payment_entity is not None and not isinstance(payment_entity, dict):
        raise ValidationError('Invalid webhook payment entity.')
    payment_entity = payment_entity or {}

    gw_payment_id = str(payment_entity.get('id') or '').strip()
    gw_order_id = str(payment_entity.get('order_id') or '').strip()

    raw_event_id = (event_id_header or '').strip()
    if not raw_event_id:
        digest = hashlib.sha256(raw_body).hexdigest()[:32]
        raw_event_id = f'{event_type or "unknown"}:{gw_payment_id or digest}'
    bounded_event_id = raw_event_id[:120]

    payload_summary = _sanitize_provider_metadata({
        'id': gw_payment_id,
        'order_id': gw_order_id,
        'status': payment_entity.get('status'),
        'amount': payment_entity.get('amount'),
        'currency': payment_entity.get('currency'),
        'error_code': payment_entity.get('error_code'),
        'error_description': payment_entity.get('error_description'),
    })

    # Step 1 (Short Tx 1): Persist or safely inspect existing WebhookEvent
    with transaction.atomic():
        try:
            with transaction.atomic():
                webhook_event = WebhookEvent.objects.create(
                    gateway=PaymentAttempt.Gateway.RAZORPAY,
                    event_id=bounded_event_id,
                    event_type=event_type[:80],
                    gateway_order_id=gw_order_id[:100],
                    gateway_payment_id=gw_payment_id[:100],
                    processing_status=WebhookEvent.ProcessingStatus.RECEIVED,
                    attempt_count=1,
                    payload_summary=payload_summary,
                )
                event_pk = webhook_event.pk
        except IntegrityError:
            existing = WebhookEvent.objects.get(event_id=bounded_event_id)
            if existing.processing_status in (
                WebhookEvent.ProcessingStatus.PROCESSED,
                WebhookEvent.ProcessingStatus.IGNORED,
            ):
                return {'status': 'duplicate_ignored', 'event_id': raw_event_id}
            event_pk = existing.pk
            if existing.processing_status == WebhookEvent.ProcessingStatus.FAILED:
                WebhookEvent.objects.filter(pk=event_pk).update(
                    attempt_count=existing.attempt_count + 1,
                    processing_status=WebhookEvent.ProcessingStatus.RECEIVED,
                    note='Retrying previously failed webhook processing.',
                )

    # Step 2 (Main Tx 2): Process with strict lock order Order -> PaymentAttempt -> Inventory -> WebhookEvent
    try:
        with transaction.atomic():
            if event_type not in ('payment.captured', 'payment.authorized', 'payment.failed'):
                webhook_event = WebhookEvent.objects.select_for_update().get(pk=event_pk)
                if webhook_event.processing_status in (
                    WebhookEvent.ProcessingStatus.PROCESSED,
                    WebhookEvent.ProcessingStatus.IGNORED,
                ):
                    return {'status': 'duplicate_ignored', 'event_id': raw_event_id}
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                webhook_event.note = 'Unsupported event type.'
                webhook_event.save(update_fields=['processing_status', 'note', 'last_attempt_at'])
                return {'status': 'ignored', 'event_id': raw_event_id}

            if (
                (gw_order_id and not _SAFE_GATEWAY_ID_PATTERN.fullmatch(gw_order_id))
                or (gw_payment_id and not _SAFE_GATEWAY_ID_PATTERN.fullmatch(gw_payment_id))
            ):
                webhook_event = WebhookEvent.objects.select_for_update().get(pk=event_pk)
                if webhook_event.processing_status in (
                    WebhookEvent.ProcessingStatus.PROCESSED,
                    WebhookEvent.ProcessingStatus.IGNORED,
                ):
                    return {'status': 'duplicate_ignored', 'event_id': raw_event_id}
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                webhook_event.note = 'Malformed gateway identifier in webhook entity.'
                webhook_event.save(update_fields=['processing_status', 'note', 'last_attempt_at'])
                return {'status': 'invalid_entity', 'event_id': raw_event_id}

            attempt_target = None
            if gw_order_id:
                attempt_target = (
                    PaymentAttempt.objects
                    .filter(
                        gateway=PaymentAttempt.Gateway.RAZORPAY,
                        gateway_order_id=gw_order_id,
                    )
                    .values('id', 'order_id')
                    .first()
                )
            elif gw_payment_id:
                attempt_target = (
                    PaymentAttempt.objects
                    .filter(
                        gateway=PaymentAttempt.Gateway.RAZORPAY,
                        gateway_payment_id=gw_payment_id,
                    )
                    .values('id', 'order_id')
                    .first()
                )

            if attempt_target is None:
                webhook_event = WebhookEvent.objects.select_for_update().get(pk=event_pk)
                if webhook_event.processing_status in (
                    WebhookEvent.ProcessingStatus.PROCESSED,
                    WebhookEvent.ProcessingStatus.IGNORED,
                ):
                    return {'status': 'duplicate_ignored', 'event_id': raw_event_id}
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                webhook_event.note = 'No matching internal payment attempt found.'
                webhook_event.save(update_fields=['processing_status', 'note', 'last_attempt_at'])
                return {'status': 'ignored', 'event_id': raw_event_id}

            # Strict canonical lock ordering: Order -> PaymentAttempt -> WebhookEvent
            locked_order = Order.objects.select_for_update().get(pk=attempt_target['order_id'])
            attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_target['id'])
            webhook_event = WebhookEvent.objects.select_for_update().get(pk=event_pk)

            if webhook_event.processing_status in (
                WebhookEvent.ProcessingStatus.PROCESSED,
                WebhookEvent.ProcessingStatus.IGNORED,
            ):
                return {'status': 'duplicate_ignored', 'event_id': raw_event_id}

            webhook_event.payment_attempt = attempt
            safe_meta = _sanitize_provider_metadata({**payment_entity, 'phase': f'webhook:{event_type}'})

            if event_type == 'payment.captured':
                if (
                    attempt.status == PaymentAttempt.Status.CAPTURED
                    and locked_order.payment_status == Order.PaymentStatus.PAID
                ):
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                    webhook_event.note = 'Payment already reconciled cleanly.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'already_reconciled', 'event_id': raw_event_id}

                if attempt.status in (
                    PaymentAttempt.Status.NEEDS_RECOVERY,
                    PaymentAttempt.Status.RECOVERY_RESOLVED,
                ):
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                    webhook_event.note = 'Late capture already recorded for manual reconciliation.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'already_reconciled', 'event_id': raw_event_id}

                if not gw_payment_id:
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                    webhook_event.note = 'Missing payment ID on capture webhook.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'invalid_entity', 'event_id': raw_event_id}

                if PaymentAttempt.objects.filter(
                    gateway_payment_id=gw_payment_id
                ).exclude(pk=attempt.pk).exists():
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                    webhook_event.note = 'Payment ID already bound to another attempt.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'conflict', 'event_id': raw_event_id}

                try:
                    amount_paise = int(payment_entity.get('amount'))
                except (TypeError, ValueError):
                    amount_paise = -1
                currency = str(payment_entity.get('currency') or '').upper()

                if amount_paise != attempt.amount_paise or currency != attempt.currency.upper():
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                    webhook_event.note = 'Amount or currency mismatch on capture webhook.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'mismatch_rejected', 'event_id': raw_event_id}

                if (
                    locked_order.order_status == Order.OrderStatus.CANCELLED
                    or is_order_payment_expired(locked_order)
                ):
                    _mark_attempt_needs_recovery(
                        locked_order,
                        attempt,
                        gateway_payment_id=gw_payment_id,
                        verified_via='webhook',
                        provider_metadata=safe_meta,
                    )
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
                    webhook_event.note = 'Captured after order expiry/cancellation; flagged for recovery.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'needs_recovery', 'event_id': raw_event_id}

                _mark_payment_captured(
                    locked_order,
                    attempt,
                    gateway_payment_id=gw_payment_id,
                    verified_via='webhook',
                    provider_metadata=safe_meta,
                )
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
                webhook_event.note = 'Payment captured and order marked paid.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                )
                return {'status': 'processed', 'event_id': raw_event_id}

            if event_type == 'payment.authorized':
                if (
                    attempt.status in (
                        PaymentAttempt.Status.CAPTURED,
                        PaymentAttempt.Status.AUTHORIZED,
                        PaymentAttempt.Status.NEEDS_RECOVERY,
                        PaymentAttempt.Status.RECOVERY_RESOLVED,
                        PaymentAttempt.Status.EXPIRED,
                    )
                    or locked_order.payment_status in (
                        Order.PaymentStatus.PAID,
                        Order.PaymentStatus.REFUNDED,
                    )
                    or locked_order.order_status == Order.OrderStatus.CANCELLED
                ):
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                    webhook_event.note = 'Authoritative/closed payment state already present; authorization event ignored.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'already_reconciled', 'event_id': raw_event_id}

                if gw_payment_id and PaymentAttempt.objects.filter(
                    gateway_payment_id=gw_payment_id
                ).exclude(pk=attempt.pk).exists():
                    webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                    webhook_event.note = 'Payment ID already bound to another attempt.'
                    webhook_event.save(
                        update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                    )
                    return {'status': 'conflict', 'event_id': raw_event_id}

                prev_st = attempt.status
                validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.AUTHORIZED)
                if gw_payment_id:
                    attempt.gateway_payment_id = gw_payment_id
                attempt.status = PaymentAttempt.Status.AUTHORIZED
                attempt.failure_code = ''
                attempt.failure_reason = ''
                attempt.unknown_reason = ''
                attempt.verification_token = ''
                attempt.provider_response_metadata = {
                    **(attempt.provider_response_metadata or {}),
                    **safe_meta,
                }
                attempt.save(
                    update_fields=[
                        'gateway_payment_id',
                        'status',
                        'failure_code',
                        'failure_reason',
                        'unknown_reason',
                        'verification_token',
                        'provider_response_metadata',
                        'updated_at',
                    ]
                )
                _record_attempt_audit(
                    attempt=attempt,
                    order=locked_order,
                    action=PaymentAttemptAuditLog.Action.PAYMENT_AUTHORIZED,
                    previous_status=prev_st,
                    new_status=PaymentAttempt.Status.AUTHORIZED,
                    gateway_payment_id=gw_payment_id,
                    note='Payment authorized via Razorpay webhook.',
                )
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
                webhook_event.note = 'Recorded authorization webhook cleanly.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                )
                return {'status': 'processed', 'event_id': raw_event_id}

            # event_type == 'payment.failed'
            if (
                attempt.status in (
                    PaymentAttempt.Status.CAPTURED,
                    PaymentAttempt.Status.EXPIRED,
                    PaymentAttempt.Status.NEEDS_RECOVERY,
                    PaymentAttempt.Status.RECOVERY_RESOLVED,
                )
                or locked_order.payment_status in (
                    Order.PaymentStatus.PAID,
                    Order.PaymentStatus.REFUNDED,
                )
            ):
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                webhook_event.note = 'Order already settled/reconciled; failed webhook ignored.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                )
                return {'status': 'already_paid_ignored', 'event_id': raw_event_id}

            prev_st = attempt.status
            validate_payment_attempt_transition(prev_st, PaymentAttempt.Status.FAILED)
            if gw_payment_id and not PaymentAttempt.objects.filter(
                gateway_payment_id=gw_payment_id
            ).exclude(pk=attempt.pk).exists():
                attempt.gateway_payment_id = gw_payment_id
            attempt.status = PaymentAttempt.Status.FAILED
            attempt.failure_code = _sanitize_failure_text(
                payment_entity.get('error_code') or 'PAYMENT_FAILED',
                max_length=80,
            )
            attempt.failure_reason = _sanitize_failure_text(
                payment_entity.get('error_description') or 'Payment failed at gateway.'
            )
            attempt.unknown_reason = ''
            attempt.verification_token = ''
            attempt.provider_response_metadata = {
                **(attempt.provider_response_metadata or {}),
                **safe_meta,
            }
            attempt.save(
                update_fields=[
                    'gateway_payment_id',
                    'status',
                    'failure_code',
                    'failure_reason',
                    'unknown_reason',
                    'verification_token',
                    'provider_response_metadata',
                    'updated_at',
                ]
            )
            _record_attempt_audit(
                attempt=attempt,
                order=locked_order,
                action=PaymentAttemptAuditLog.Action.PAYMENT_FAILED,
                previous_status=prev_st,
                new_status=PaymentAttempt.Status.FAILED,
                gateway_payment_id=gw_payment_id,
                note=attempt.failure_reason,
            )
            if locked_order.order_status == Order.OrderStatus.CANCELLED:
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
                webhook_event.note = 'Recorded failed payment webhook for already-cancelled order.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
                )
                return {'status': 'processed', 'event_id': raw_event_id}

            locked_order.payment_status = Order.PaymentStatus.FAILED
            locked_order.save(update_fields=['payment_status', 'updated_at'])
            notify_payment_failed(locked_order, attempt)

            webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
            webhook_event.note = 'Recorded failed payment webhook without releasing stock.'
            webhook_event.save(
                update_fields=['payment_attempt', 'processing_status', 'note', 'last_attempt_at']
            )
            return {'status': 'processed', 'event_id': raw_event_id}
    except Exception as exc:
        # Preserve WebhookEvent as FAILED after Tx 2 rolls back cleanly for investigation/retry
        with transaction.atomic():
            WebhookEvent.objects.filter(pk=event_pk).update(
                processing_status=WebhookEvent.ProcessingStatus.FAILED,
                note=f'Processing failed cleanly: {type(exc).__name__}'[:255],
            )
        raise


_UTR_REFERENCE_REGEX = re.compile(r'^[A-Z0-9][A-Z0-9._-]{7,49}$')
_DISALLOWED_UTR_PLACEHOLDERS = {
    'TEST1234',
    'TEST0000',
    'PAIDNOWW',
    'PAYMENT1',
    'COMPLETED',
    'SCREENSHOT',
    'PENDING1',
    'NOTAVAILABLE',
}


def get_active_merchant_upi_config():
    """Return the currently active MerchantUPIQRConfig if it has an uploaded QR image."""
    config = (
        MerchantUPIQRConfig.objects
        .filter(is_active=True)
        .order_by('-updated_at', '-id')
        .first()
    )
    if config is None or not config.qr_image or not config.merchant_name:
        return None
    return config


def is_upi_qr_configured():
    return get_active_merchant_upi_config() is not None


def _build_safe_qr_payload(config, *, request=None):
    if config is None or not config.qr_image:
        return {
            'enabled': False,
            'merchant_name': '',
            'upi_id': '',
            'qr_image_url': '',
            'instructions': '',
        }

    qr_url = config.qr_image.url
    if request is not None and qr_url:
        qr_url = request.build_absolute_uri(qr_url)

    return {
        'enabled': bool(config.is_active),
        'merchant_name': config.merchant_name,
        'upi_id': config.upi_id or '',
        'qr_image_url': qr_url,
        'instructions': config.instructions or '',
    }


def get_safe_merchant_upi_config(*, request=None, fallback_to_latest=False):
    config = get_active_merchant_upi_config()
    if config is None and fallback_to_latest:
        config = (
            MerchantUPIQRConfig.objects
            .order_by('-is_active', '-updated_at', '-id')
            .first()
        )
        if config is None or not config.qr_image:
            config = None
    return _build_safe_qr_payload(config, request=request)


def normalize_upi_reference(raw_value):
    """Normalize and validate an incoming UPI transaction / UTR reference without hardcoding one app's format."""
    cleaned = re.sub(r'\s+', '', str(raw_value or '').strip()).upper()
    if not cleaned:
        raise ValidationError('Enter your UPI transaction / UTR reference number.')
    if not _UTR_REFERENCE_REGEX.fullmatch(cleaned):
        raise ValidationError(
            'Enter a valid UPI / bank reference (8 to 50 letters, numbers, hyphens, dots, or underscores).'
        )

    core_chars = cleaned.replace('-', '').replace('_', '').replace('.', '')
    if len(core_chars) < 8 or len(set(core_chars)) < 2 or cleaned in _DISALLOWED_UTR_PLACEHOLDERS:
        raise ValidationError('Please enter the actual UPI transaction / UTR reference shown in your payment app.')

    return cleaned


def submit_manual_upi_utr(order, *, raw_utr, payer_note=''):
    """Record a customer UTR against an order without ever auto-confirming payment or deducting stock."""
    normalized_utr = normalize_upi_reference(raw_utr)
    sanitized_note = _sanitize_failure_text(payer_note, max_length=255)
    expired_submission = None
    expired_order = None

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.payment_method != Order.PaymentMethod.UPI_QR:
            raise PaymentStateError(
                'UTR submission is only allowed for PhonePe / UPI QR orders.',
                status_code=400,
                code='invalid_payment_method',
            )

        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'Payment for this order is already verified and marked Paid.',
                status_code=409,
                code='already_paid',
            )

        if locked_order.manual_upi_payments.filter(
            status=ManualUPIPayment.Status.PENDING_VERIFICATION
        ).exists():
            raise PaymentStateError(
                'A payment reference is already submitted and awaiting verification for this order.',
                status_code=409,
                code='pending_verification_exists',
            )

        if locked_order.manual_upi_payments.filter(
            utr_number=normalized_utr,
            status=ManualUPIPayment.Status.REJECTED,
        ).exists():
            raise PaymentStateError(
                'This payment reference was previously rejected for this order. Please check your receipt and enter the correct reference.',
                status_code=400,
                code='utr_previously_rejected',
            )

        if ManualUPIPayment.objects.filter(
            utr_number=normalized_utr,
            status__in=[
                ManualUPIPayment.Status.PENDING_VERIFICATION,
                ManualUPIPayment.Status.VERIFIED,
                ManualUPIPayment.Status.NEEDS_RECOVERY,
            ],
        ).exists():
            raise PaymentStateError(
                'This UPI / UTR reference has already been submitted for another order.',
                status_code=409,
                code='duplicate_utr',
            )

        qr_config = get_active_merchant_upi_config() or (
            MerchantUPIQRConfig.objects.order_by('-updated_at', '-id').first()
        )
        expected_amount = Decimal(locked_order.total).quantize(Decimal('0.01'))
        if expected_amount <= 0:
            raise PaymentStateError(
                'Order payable amount must be greater than zero.',
                status_code=400,
                code='invalid_amount',
            )

        is_expired_or_cancelled = (
            locked_order.order_status == Order.OrderStatus.CANCELLED
            or is_order_payment_expired(locked_order)
        )

        if is_expired_or_cancelled:
            if locked_order.manual_upi_payments.filter(
                status=ManualUPIPayment.Status.NEEDS_RECOVERY
            ).exists():
                raise PaymentStateError(
                    'A late payment reference is already flagged for manual recovery on this expired order.',
                    status_code=409,
                    code='recovery_already_flagged',
                )

            if locked_order.order_status != Order.OrderStatus.CANCELLED:
                locked_order, _ = transition_order_status(
                    locked_order,
                    Order.OrderStatus.CANCELLED,
                    changed_by=None,
                    note='Order cancelled automatically because the UPI QR payment window expired.',
                    is_customer_visible=True,
                    is_auto_expired=True,
                )

            try:
                with transaction.atomic():
                    expired_submission = ManualUPIPayment.objects.create(
                        order=locked_order,
                        merchant_qr_config=qr_config,
                        merchant_name_snapshot=qr_config.merchant_name if qr_config else '',
                        merchant_upi_id_snapshot=qr_config.upi_id if qr_config else '',
                        utr_number=normalized_utr,
                        expected_amount=expected_amount,
                        currency=getattr(settings, 'RAZORPAY_CURRENCY', 'INR'),
                        payer_note=sanitized_note,
                        status=ManualUPIPayment.Status.NEEDS_RECOVERY,
                        review_note='Late UTR submitted after order expiry or cancellation. Inventory already released.',
                    )
            except IntegrityError as exc:
                raise PaymentStateError(
                    'This UPI / UTR reference has already been submitted for another order.',
                    status_code=409,
                    code='duplicate_utr',
                ) from exc

            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=expired_submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.RECOVERY_FLAGGED,
                previous_status='',
                new_status=ManualUPIPayment.Status.NEEDS_RECOVERY,
                utr_snapshot=expired_submission.utr_number,
                expected_amount=expired_submission.expected_amount,
                actor=None,
                note=(
                    sanitized_note
                    or 'Customer submitted UPI reference after order expiry/cancellation. Reserved stock released; manual recovery required.'
                ),
            )
            notify_late_payment_reconciliation(
                locked_order,
                source_key=f'upi_sub:{expired_submission.id}',
            )
            queue_order_email_notifications(
                locked_order,
                event='late_payment_reconciliation',
                entity_suffix=f':utr:{expired_submission.id}',
                extra_rows=[
                    ('URGENT RECOVERY', 'Late UTR submitted AFTER order expiry/cancellation (stock released).'),
                    ('Submission Reference', expired_submission.reference),
                    ('Submitted UTR / Ref', expired_submission.utr_number),
                    ('Expected Amount', f'Rs. {expired_submission.expected_amount:.2f}'),
                ],
            )
            expired_order = locked_order
        else:
            try:
                with transaction.atomic():
                    submission = ManualUPIPayment.objects.create(
                        order=locked_order,
                        merchant_qr_config=qr_config,
                        merchant_name_snapshot=qr_config.merchant_name if qr_config else '',
                        merchant_upi_id_snapshot=qr_config.upi_id if qr_config else '',
                        utr_number=normalized_utr,
                        expected_amount=expected_amount,
                        currency=getattr(settings, 'RAZORPAY_CURRENCY', 'INR'),
                        payer_note=sanitized_note,
                        status=ManualUPIPayment.Status.PENDING_VERIFICATION,
                    )
            except IntegrityError as exc:
                raise PaymentStateError(
                    'This UPI / UTR reference cannot be reused or another submission is already awaiting verification.',
                    status_code=409,
                    code='duplicate_utr',
                ) from exc

            locked_order.payment_status = Order.PaymentStatus.PENDING_VERIFICATION
            locked_order.save(update_fields=['payment_status', 'updated_at'])

            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.UTR_SUBMITTED,
                previous_status='',
                new_status=ManualUPIPayment.Status.PENDING_VERIFICATION,
                utr_snapshot=submission.utr_number,
                expected_amount=submission.expected_amount,
                actor=None,
                note=sanitized_note or 'Customer submitted UPI reference for manual verification.',
            )

            queue_order_email_notifications(
                locked_order,
                event='upi_utr_submitted',
                entity_suffix=f':utr:{submission.id}',
                extra_rows=[
                    ('Submission Reference', submission.reference),
                    ('Submitted UTR / Ref', submission.utr_number),
                    ('Expected Amount', f'Rs. {submission.expected_amount:.2f}'),
                ],
            )

    if expired_submission is not None:
        raise PaymentExpiredError(
            'This order expired or was cancelled and its reserved stock has been released. '
            'Your payment reference has been flagged for manual recovery review.',
            submission=expired_submission,
            order=expired_order,
        )

    return submission, locked_order


def _require_authorised_staff_reviewer(admin_user):
    if (
        admin_user is None
        or not getattr(admin_user, 'is_authenticated', False)
        or not getattr(admin_user, 'is_active', False)
        or not getattr(admin_user, 'is_staff', False)
    ):
        raise PermissionDenied(
            'Only an active authorised administrator can approve or reject manual UPI payments.'
        )


def approve_manual_upi_payment(manual_payment, *, admin_user, review_note=''):
    """Mark a manual UPI submission verified and mark order Paid (keeping stock reserved until shipment/pickup)."""
    _require_authorised_staff_reviewer(admin_user)
    cleaned_note = (review_note or '').strip()
    recovery_flagged_submission = None
    recovery_flagged_order = None

    with transaction.atomic():
        order_id = (
            ManualUPIPayment.objects
            .filter(pk=manual_payment.pk)
            .values_list('order_id', flat=True)
            .first()
        )
        if order_id is None:
            raise PaymentStateError('Payment submission not found.', status_code=404, code='not_found')

        locked_order = Order.objects.select_for_update().get(pk=order_id)
        locked_submission = (
            ManualUPIPayment.objects
            .select_for_update()
            .get(pk=manual_payment.pk)
        )

        if locked_submission.status != ManualUPIPayment.Status.PENDING_VERIFICATION:
            raise PaymentStateError(
                f'Only submissions in Pending Verification status can be approved (current: {locked_submission.get_status_display()}).',
                status_code=400,
                code='invalid_submission_state',
            )
        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'This order is already marked Paid.',
                status_code=409,
                code='already_paid',
            )
        if locked_submission.expected_amount != Decimal(locked_order.total).quantize(Decimal('0.01')):
            raise PaymentStateError(
                'Submission expected amount does not match the current server order total.',
                status_code=409,
                code='amount_mismatch',
            )

        if (
            locked_order.order_status == Order.OrderStatus.CANCELLED
            or is_order_payment_expired(locked_order)
        ):
            if locked_order.order_status != Order.OrderStatus.CANCELLED:
                locked_order, _ = transition_order_status(
                    locked_order,
                    Order.OrderStatus.CANCELLED,
                    changed_by=admin_user,
                    note='Order expired before UPI payment verification; reserved stock released.',
                    is_customer_visible=True,
                    is_auto_expired=True,
                )
                locked_submission.refresh_from_db()

            prev_status = locked_submission.status
            now = timezone.now()
            locked_submission.status = ManualUPIPayment.Status.NEEDS_RECOVERY
            locked_submission.reviewed_by = admin_user
            locked_submission.reviewed_at = now
            locked_submission.review_note = (
                cleaned_note
                or 'Late payment verified after order expiry or cancellation. Reserved stock already released; resolve via manual recovery.'
            )
            locked_submission.save(
                update_fields=[
                    'status',
                    'reviewed_by',
                    'reviewed_at',
                    'review_note',
                    'updated_at',
                ]
            )
            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=locked_submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.RECOVERY_FLAGGED,
                previous_status=prev_status,
                new_status=ManualUPIPayment.Status.NEEDS_RECOVERY,
                utr_snapshot=locked_submission.utr_number,
                expected_amount=locked_submission.expected_amount,
                actor=admin_user,
                note=locked_submission.review_note,
            )
            OrderStatusHistory.objects.create(
                order=locked_order,
                previous_status=locked_order.order_status,
                new_status=locked_order.order_status,
                changed_by=admin_user,
                note=(
                    f'Manual UPI {locked_submission.reference} ({locked_submission.utr_number}) '
                    'flagged for late-payment recovery after order expiry/cancellation.'
                ),
                is_customer_visible=False,
            )
            notify_late_payment_reconciliation(
                locked_order,
                source_key=f'upi_ver:{locked_submission.id}',
            )
            queue_order_email_notifications(
                locked_order,
                event='late_payment_reconciliation',
                entity_suffix=f':upi:{locked_submission.id}',
                extra_rows=[
                    ('URGENT RECOVERY', 'Late UPI payment flagged AFTER expiry/cancellation.'),
                    ('Submission Reference', locked_submission.reference),
                    ('Submitted UTR / Ref', locked_submission.utr_number),
                    ('Expected Amount', f'Rs. {locked_submission.expected_amount:.2f}'),
                ],
            )
            recovery_flagged_submission = locked_submission
            recovery_flagged_order = locked_order
        else:
            previous_status = locked_submission.status
            now = timezone.now()
            locked_submission.status = ManualUPIPayment.Status.VERIFIED
            locked_submission.rejection_reason = ''
            if cleaned_note:
                locked_submission.review_note = cleaned_note
            locked_submission.reviewed_by = admin_user
            locked_submission.reviewed_at = now
            locked_submission.save(
                update_fields=[
                    'status',
                    'rejection_reason',
                    'review_note',
                    'reviewed_by',
                    'reviewed_at',
                    'updated_at',
                ]
            )

            # Mark order Paid while preserving RESERVED stock until shipped/picked_up.
            locked_order.payment_status = Order.PaymentStatus.PAID
            locked_order.save(update_fields=['payment_status', 'updated_at'])

            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=locked_submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.APPROVED_PAID,
                previous_status=previous_status,
                new_status=ManualUPIPayment.Status.VERIFIED,
                utr_snapshot=locked_submission.utr_number,
                expected_amount=locked_submission.expected_amount,
                actor=admin_user,
                note=cleaned_note or 'Verified incoming transaction against merchant account and marked order Paid.',
            )

            notify_payment_captured(locked_order)
            queue_order_email_notifications(
                locked_order,
                event='payment_captured',
            )

    if recovery_flagged_submission is not None:
        raise PaymentExpiredError(
            'Order expired or was cancelled before payment approval, and reserved stock has been released. '
            'This submission was moved to Late Payment (Recovery Needed) for manual refund or replacement handling.',
            submission=recovery_flagged_submission,
            order=recovery_flagged_order,
        )

    return locked_submission, locked_order


def validate_refund_evidence(
    *,
    is_razorpay,
    expected_amount,
    existing_refs=(),
    refund_reference='',
    refund_amount=None,
    refund_confirmed_at=None,
):
    """Enforce structured provider refund evidence before marking any recovery as refunded."""
    cleaned_ref = ' '.join(str(refund_reference or '').split()).strip()
    if not cleaned_ref:
        raise ValidationError(
            'A verified provider refund confirmation/reference ID is required before marking Refunded.'
        )

    if is_razorpay:
        if not _RAZORPAY_REFUND_ID_PATTERN.fullmatch(cleaned_ref):
            raise ValidationError(
                'Enter a valid Razorpay refund confirmation ID starting with "rfnd_" '
                '(e.g. rfnd_TestRefund123).'
            )
    else:
        cleaned_ref = normalize_upi_reference(cleaned_ref)

    disallowed = {
        str(val or '').strip().upper()
        for val in existing_refs
        if val not in (None, '')
    }
    if cleaned_ref.upper() in disallowed:
        raise ValidationError(
            'Refund confirmation reference cannot duplicate the payment ID, gateway order ID, '
            'order number, or incoming UTR.'
        )

    if refund_amount in (None, ''):
        raise ValidationError('Enter the verified refund amount before marking Refunded.')
    try:
        parsed_amount = Decimal(str(refund_amount)).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError('Enter a valid decimal refund amount.') from exc

    max_amount = Decimal(expected_amount).quantize(Decimal('0.01'))
    if parsed_amount <= Decimal('0.00') or parsed_amount > max_amount:
        raise ValidationError(
            f'Refund amount must be greater than Rs. 0.00 and cannot exceed Rs. {max_amount:.2f}.'
        )

    if refund_confirmed_at in (None, ''):
        raise ValidationError('Provide the refund confirmation timestamp.')
    if timezone.is_naive(refund_confirmed_at):
        refund_confirmed_at = timezone.make_aware(
            refund_confirmed_at,
            timezone.get_current_timezone(),
        )
    if refund_confirmed_at > timezone.now() + timedelta(minutes=5):
        raise ValidationError('Refund confirmation timestamp cannot be in the future.')

    return cleaned_ref, parsed_amount, refund_confirmed_at


def resolve_manual_upi_recovery(
    manual_payment,
    *,
    admin_user,
    resolution,
    review_note='',
    refund_reference='',
    refund_amount=None,
    refund_confirmed_at=None,
):
    """Resolve a late UPI payment after expiry without altering released inventory."""
    _require_authorised_staff_reviewer(admin_user)
    if resolution not in ('refunded', 'reordered'):
        raise ValidationError('Select a valid recovery resolution (refunded or reordered).')
    cleaned_note = (review_note or '').strip()
    if not cleaned_note:
        raise ValidationError('Enter a recovery audit note (e.g. refund UTR or replacement order number).')

    with transaction.atomic():
        order_id = (
            ManualUPIPayment.objects
            .filter(pk=manual_payment.pk)
            .values_list('order_id', flat=True)
            .first()
        )
        if order_id is None:
            raise PaymentStateError('Payment submission not found.', status_code=404, code='not_found')

        locked_order = Order.objects.select_for_update().get(pk=order_id)
        locked_submission = (
            ManualUPIPayment.objects
            .select_for_update()
            .get(pk=manual_payment.pk)
        )

        if locked_submission.status != ManualUPIPayment.Status.NEEDS_RECOVERY:
            raise PaymentStateError(
                'Only submissions in Late Payment (Recovery Needed) status can be resolved.',
                status_code=400,
                code='invalid_recovery_state',
            )

        validated_ref = ''
        validated_amt = None
        validated_ts = None
        if resolution == 'refunded':
            validated_ref, validated_amt, validated_ts = validate_refund_evidence(
                is_razorpay=False,
                expected_amount=locked_submission.expected_amount,
                existing_refs=(
                    locked_submission.utr_number,
                    locked_submission.reference,
                    locked_order.order_number,
                ),
                refund_reference=refund_reference,
                refund_amount=refund_amount,
                refund_confirmed_at=refund_confirmed_at,
            )

        prev_status = locked_submission.status
        now = timezone.now()
        evidence_prefix = (
            f'[REFUNDED | Ref: {validated_ref} | Rs. {validated_amt:.2f}] '
            if resolution == 'refunded'
            else '[REORDERED] '
        )
        formatted_note = f'{evidence_prefix}{cleaned_note}'
        locked_submission.status = ManualUPIPayment.Status.RECOVERY_RESOLVED
        locked_submission.review_note = formatted_note
        locked_submission.reviewed_by = admin_user
        locked_submission.reviewed_at = now
        if resolution == 'refunded':
            locked_submission.refund_reference = validated_ref
            locked_submission.refund_amount = validated_amt
            locked_submission.refund_confirmed_at = validated_ts
        locked_submission.save(
            update_fields=[
                'status',
                'review_note',
                'reviewed_by',
                'reviewed_at',
                'refund_reference',
                'refund_amount',
                'refund_confirmed_at',
                'updated_at',
            ]
        )

        if resolution == 'refunded' and locked_order.payment_status != Order.PaymentStatus.REFUNDED:
            locked_order.payment_status = Order.PaymentStatus.REFUNDED
            locked_order.save(update_fields=['payment_status', 'updated_at'])

        ManualUPIPaymentAuditLog.objects.create(
            manual_payment=locked_submission,
            order=locked_order,
            action=ManualUPIPaymentAuditLog.Action.RECOVERY_RESOLVED,
            previous_status=prev_status,
            new_status=ManualUPIPayment.Status.RECOVERY_RESOLVED,
            utr_snapshot=locked_submission.utr_number,
            expected_amount=locked_submission.expected_amount,
            refund_reference=validated_ref,
            refund_amount=validated_amt,
            refund_confirmed_at=validated_ts,
            actor=admin_user,
            note=formatted_note,
        )
        OrderStatusHistory.objects.create(
            order=locked_order,
            previous_status=locked_order.order_status,
            new_status=locked_order.order_status,
            changed_by=admin_user,
            note=f'Late UPI recovery resolved ({resolution}): {cleaned_note}',
            is_customer_visible=False,
        )

    return locked_submission, locked_order


def resolve_payment_attempt_recovery(
    payment_attempt,
    *,
    admin_user,
    resolution,
    review_note='',
    refund_reference='',
    refund_amount=None,
    refund_confirmed_at=None,
):
    """Resolve a late Razorpay PaymentAttempt after expiry/cancellation without altering stock."""
    _require_authorised_staff_reviewer(admin_user)
    if resolution not in ('refunded', 'reordered'):
        raise ValidationError('Select a valid recovery resolution (refunded or reordered).')
    cleaned_note = (review_note or '').strip()
    if not cleaned_note:
        raise ValidationError('Enter a reconciliation audit note (e.g. Razorpay refund ID or replacement order number).')

    with transaction.atomic():
        order_id = (
            PaymentAttempt.objects
            .filter(pk=payment_attempt.pk)
            .values_list('order_id', flat=True)
            .first()
        )
        if order_id is None:
            raise PaymentStateError('Payment attempt not found.', status_code=404, code='not_found')

        locked_order = Order.objects.select_for_update().get(pk=order_id)
        locked_attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)

        if locked_attempt.status != PaymentAttempt.Status.NEEDS_RECOVERY:
            raise PaymentStateError(
                'Only gateway payments in Late Capture (Recovery Needed) status can be resolved.',
                status_code=400,
                code='invalid_recovery_state',
            )

        validate_payment_attempt_transition(
            locked_attempt.status,
            PaymentAttempt.Status.RECOVERY_RESOLVED,
        )

        validated_ref = ''
        validated_amt = None
        validated_ts = None
        if resolution == 'refunded':
            validated_ref, validated_amt, validated_ts = validate_refund_evidence(
                is_razorpay=True,
                expected_amount=locked_attempt.amount,
                existing_refs=(
                    locked_attempt.gateway_payment_id,
                    locked_attempt.gateway_order_id,
                    locked_attempt.reference,
                    locked_order.order_number,
                ),
                refund_reference=refund_reference,
                refund_amount=refund_amount,
                refund_confirmed_at=refund_confirmed_at,
            )

        prev_status = locked_attempt.status
        now = timezone.now()
        evidence_prefix = (
            f'[REFUNDED | Ref: {validated_ref} | Rs. {validated_amt:.2f}] '
            if resolution == 'refunded'
            else '[REORDERED] '
        )
        formatted_note = f'{evidence_prefix}{cleaned_note}'
        locked_attempt.status = PaymentAttempt.Status.RECOVERY_RESOLVED
        locked_attempt.recovery_note = formatted_note
        locked_attempt.recovery_resolved_by = admin_user
        locked_attempt.recovery_resolved_at = now
        if resolution == 'refunded':
            locked_attempt.refund_reference = validated_ref
            locked_attempt.refund_amount = validated_amt
            locked_attempt.refund_confirmed_at = validated_ts
        locked_attempt.save(
            update_fields=[
                'status',
                'recovery_note',
                'recovery_resolved_by',
                'recovery_resolved_at',
                'refund_reference',
                'refund_amount',
                'refund_confirmed_at',
                'updated_at',
            ]
        )

        if resolution == 'refunded' and locked_order.payment_status != Order.PaymentStatus.REFUNDED:
            locked_order.payment_status = Order.PaymentStatus.REFUNDED
            locked_order.save(update_fields=['payment_status', 'updated_at'])

        _record_attempt_audit(
            attempt=locked_attempt,
            order=locked_order,
            action=PaymentAttemptAuditLog.Action.RECOVERY_RESOLVED,
            previous_status=prev_status,
            new_status=PaymentAttempt.Status.RECOVERY_RESOLVED,
            gateway_payment_id=locked_attempt.gateway_payment_id or '',
            refund_reference=validated_ref,
            refund_amount=validated_amt,
            refund_confirmed_at=validated_ts,
            actor=admin_user,
            note=formatted_note,
        )
        OrderStatusHistory.objects.create(
            order=locked_order,
            previous_status=locked_order.order_status,
            new_status=locked_order.order_status,
            changed_by=admin_user,
            note=f'Late gateway payment recovery resolved ({resolution}): {cleaned_note}',
            is_customer_visible=False,
        )

    return locked_attempt, locked_order


def resolve_order_reconciliation(
    order,
    *,
    admin_user,
    resolution,
    review_note='',
    refund_reference='',
    refund_amount=None,
    refund_confirmed_at=None,
):
    """Unified staff entry point to resolve all pending late-payment recovery items for an Order."""
    _require_authorised_staff_reviewer(admin_user)
    if resolution not in ('refunded', 'reordered'):
        raise ValidationError('Select a valid reconciliation resolution (refunded or reordered).')
    cleaned_note = (review_note or '').strip()
    if not cleaned_note:
        raise ValidationError('Enter a reconciliation audit note before saving.')

    resolved_count = 0
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        recovery_attempts = list(
            PaymentAttempt.objects
            .select_for_update()
            .filter(order=locked_order, status=PaymentAttempt.Status.NEEDS_RECOVERY)
            .order_by('id')
        )
        recovery_upis = list(
            ManualUPIPayment.objects
            .select_for_update()
            .filter(order=locked_order, status=ManualUPIPayment.Status.NEEDS_RECOVERY)
            .order_by('id')
        )
        if not recovery_attempts and not recovery_upis:
            raise PaymentStateError(
                'This order does not have any pending late-payment reconciliation items.',
                status_code=400,
                code='no_reconciliation_pending',
            )

        for attempt in recovery_attempts:
            resolve_payment_attempt_recovery(
                attempt,
                admin_user=admin_user,
                resolution=resolution,
                review_note=cleaned_note,
                refund_reference=refund_reference,
                refund_amount=refund_amount,
                refund_confirmed_at=refund_confirmed_at,
            )
            resolved_count += 1

        for upi in recovery_upis:
            resolve_manual_upi_recovery(
                upi,
                admin_user=admin_user,
                resolution=resolution,
                review_note=cleaned_note,
                refund_reference=refund_reference,
                refund_amount=refund_amount,
                refund_confirmed_at=refund_confirmed_at,
            )
            resolved_count += 1

        locked_order.refresh_from_db()

    return resolved_count, locked_order


def reject_manual_upi_payment(
    manual_payment,
    *,
    admin_user,
    rejection_reason,
    review_note='',
):
    """Reject an unmatched or invalid UTR while keeping order fulfilment blocked."""
    _require_authorised_staff_reviewer(admin_user)
    cleaned_reason = _sanitize_failure_text(rejection_reason, max_length=255)
    if not cleaned_reason:
        raise ValidationError('Provide a rejection reason so the customer knows why verification failed.')
    cleaned_note = (review_note or '').strip()

    with transaction.atomic():
        order_id = (
            ManualUPIPayment.objects
            .filter(pk=manual_payment.pk)
            .values_list('order_id', flat=True)
            .first()
        )
        if order_id is None:
            raise PaymentStateError('Payment submission not found.', status_code=404, code='not_found')

        locked_order = Order.objects.select_for_update().get(pk=order_id)
        locked_submission = (
            ManualUPIPayment.objects
            .select_for_update()
            .get(pk=manual_payment.pk)
        )

        if locked_submission.status != ManualUPIPayment.Status.PENDING_VERIFICATION:
            raise PaymentStateError(
                f'Only submissions in Pending Verification status can be rejected (current: {locked_submission.get_status_display()}).',
                status_code=400,
                code='invalid_submission_state',
            )
        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'Cannot reject a submission on an order that is already Paid.',
                status_code=409,
                code='already_paid',
            )

        previous_status = locked_submission.status
        now = timezone.now()
        locked_submission.status = ManualUPIPayment.Status.REJECTED
        locked_submission.rejection_reason = cleaned_reason
        if cleaned_note:
            locked_submission.review_note = cleaned_note
        locked_submission.reviewed_by = admin_user
        locked_submission.reviewed_at = now
        locked_submission.save(
            update_fields=[
                'status',
                'rejection_reason',
                'review_note',
                'reviewed_by',
                'reviewed_at',
                'updated_at',
            ]
        )

        locked_order.payment_status = Order.PaymentStatus.FAILED
        locked_order.save(update_fields=['payment_status', 'updated_at'])

        ManualUPIPaymentAuditLog.objects.create(
            manual_payment=locked_submission,
            order=locked_order,
            action=ManualUPIPaymentAuditLog.Action.REJECTED,
            previous_status=previous_status,
            new_status=ManualUPIPayment.Status.REJECTED,
            utr_snapshot=locked_submission.utr_number,
            expected_amount=locked_submission.expected_amount,
            actor=admin_user,
            note=cleaned_note or cleaned_reason,
        )

        notify_manual_upi_rejected(locked_order, locked_submission)
        queue_order_email_notifications(
            locked_order,
            event='upi_payment_rejected',
            entity_suffix=f':utr:{locked_submission.id}',
            context_data={
                'submission_ref': locked_submission.reference,
                'rejection_reason': cleaned_reason,
            },
        )

    return locked_submission, locked_order


def expire_manual_upi_for_order(order, *, actor=None, note=''):
    """Mark pending manual UPI submissions expired when an order is cancelled."""
    with transaction.atomic():
        pending_qs = list(
            ManualUPIPayment.objects
            .select_for_update()
            .filter(
                order=order,
                status=ManualUPIPayment.Status.PENDING_VERIFICATION,
            )
        )
        now = timezone.now()
        for submission in pending_qs:
            prev_status = submission.status
            submission.status = ManualUPIPayment.Status.EXPIRED
            submission.reviewed_by = actor
            submission.reviewed_at = now
            submission.save(
                update_fields=['status', 'reviewed_by', 'reviewed_at', 'updated_at']
            )
            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=submission,
                order=order,
                action=ManualUPIPaymentAuditLog.Action.EXPIRED,
                previous_status=prev_status,
                new_status=ManualUPIPayment.Status.EXPIRED,
                utr_snapshot=submission.utr_number,
                expected_amount=submission.expected_amount,
                actor=actor,
                note=(note or 'Order cancelled before payment verification.').strip(),
            )
