import html
import logging
import os
import re
from decimal import Decimal
from django.conf import settings
from django.db import transaction
from notifications.email_providers import EmailProviderPermanentError
from notifications.models import EmailOutbox
from notifications.outbox import (
    dispatch_email_outbox_entries,
    queue_email_outbox_event,
)
from .models import Order

logger = logging.getLogger(__name__)

_CUSTOMER_LIFECYCLE_CONTENT = {
    'order_confirmed': {
        'eyebrow': 'ISRA MOBILES // ORDER CONFIRMED',
        'subject': 'ISRA MOBILES — Order Confirmed ({order_number})',
        'heading': 'Your order is confirmed',
        'intro': (
            'Hi {customer_name}, we have confirmed your order {order_number} and are preparing it next.'
        ),
    },
    'order_ready_for_pickup': {
        'eyebrow': 'ISRA MOBILES // READY FOR PICKUP',
        'subject': 'ISRA MOBILES — Ready for Store Pickup ({order_number})',
        'heading': 'Your order is ready for pickup',
        'intro': (
            'Hi {customer_name}, your order {order_number} is ready to collect from the ISRA MOBILES store.'
        ),
    },
    'order_shipped': {
        'eyebrow': 'ISRA MOBILES // ORDER SHIPPED',
        'subject': 'ISRA MOBILES — Order Shipped ({order_number})',
        'heading': 'Your order has been shipped',
        'intro': (
            'Hi {customer_name}, your order {order_number} is on the way.'
        ),
    },
    'order_delivered': {
        'eyebrow': 'ISRA MOBILES // ORDER DELIVERED',
        'subject': 'ISRA MOBILES — Order Delivered ({order_number})',
        'heading': 'Your order has been delivered',
        'intro': (
            'Hi {customer_name}, your order {order_number} has been marked as delivered. Thank you for shopping with ISRA MOBILES.'
        ),
    },
    'order_picked_up': {
        'eyebrow': 'ISRA MOBILES // ORDER PICKED UP',
        'subject': 'ISRA MOBILES — Order Picked Up ({order_number})',
        'heading': 'Your order has been picked up',
        'intro': (
            'Hi {customer_name}, your store pickup for order {order_number} is complete. Thank you for visiting ISRA MOBILES.'
        ),
    },
    'order_cancelled': {
        'eyebrow': 'ISRA MOBILES // ORDER CANCELLED',
        'subject': 'ISRA MOBILES — Order Cancelled ({order_number})',
        'heading': 'Your order has been cancelled',
        'intro': (
            'Hi {customer_name}, your order {order_number} has been cancelled and any active stock reservation has been released.'
        ),
    },
    'order_expired_cancelled': {
        'eyebrow': 'ISRA MOBILES // PAYMENT WINDOW EXPIRED',
        'subject': 'ISRA MOBILES — Order Expired & Cancelled ({order_number})',
        'heading': 'Unpaid order cancelled after payment window expired',
        'intro': (
            'Hi {customer_name}, payment was not completed within the checkout window for order {order_number}, so the order was automatically cancelled and reserved stock has been released.'
        ),
    },
    'upi_payment_rejected': {
        'eyebrow': 'ISRA MOBILES // UPI PAYMENT UPDATE',
        'subject': 'ISRA MOBILES — UPI Payment Verification Update ({order_number})',
        'heading': 'UPI reference could not be matched',
        'intro': (
            'Hi {customer_name}, we could not match your submitted UPI payment reference for order {order_number} with our merchant statement yet. Open your order page to submit a valid reference or check payment details.'
        ),
    },
    'late_payment_reconciliation': {
        'eyebrow': 'ISRA MOBILES // PAYMENT REVIEW IN PROGRESS',
        'subject': 'ISRA MOBILES — Payment Received After Cancellation / Expiry ({order_number})',
        'heading': 'Payment received — manual review in progress',
        'intro': (
            'Hi {customer_name}, we recorded a late payment confirmation for order {order_number} '
            'after the order had already expired or been cancelled. Because the order was closed and '
            'reserved stock was released, it cannot be automatically shipped or confirmed. Our team is '
            'reviewing this payment and will coordinate refund or next steps with you.'
        ),
    },
    'payment_outcome_unknown': {
        'eyebrow': 'ISRA MOBILES // PAYMENT CONFIRMATION PENDING',
        'subject': 'ISRA MOBILES — Payment Confirmation Pending ({order_number})',
        'heading': 'Payment confirmation timed out — check before retrying',
        'intro': (
            'Hi {customer_name}, a gateway timeout occurred while communicating with Razorpay for order '
            '{order_number}. Please check your order status in My Orders before paying again so you are '
            'never charged twice.'
        ),
    },
}

OWNER_ALERT_EVENTS = (
    'order_placed',
    'payment_captured',
    'upi_utr_submitted',
    'order_cancelled',
    'late_payment_reconciliation',
    'payment_outcome_unknown',
)

CUSTOMER_SUPPRESSED_EVENTS = (
    'upi_utr_submitted',
)

PAYMENT_EVENTS = (
    'payment_captured',
    'upi_utr_submitted',
    'upi_payment_rejected',
    'late_payment_reconciliation',
    'payment_outcome_unknown',
)


def get_shop_owner_emails():
    raw_value = (
        getattr(settings, 'SHOP_OWNER_EMAIL', '')
        or os.getenv('SHOP_OWNER_EMAIL', '')
    )
    candidates = re.split(r'[,;]+', str(raw_value or ''))
    emails = []
    seen = set()
    for candidate in candidates:
        cleaned = candidate.strip()
        lowered = cleaned.lower()
        if cleaned and '@' in cleaned and lowered not in seen:
            seen.add(lowered)
            emails.append(cleaned)
    return emails


def get_customer_order_email(order):
    """Return a customer email only when the owning Customer account holds a verified email."""
    direct_email = (getattr(order, 'customer_email', '') or '').strip().lower()
    customer = getattr(order, 'customer', None)
    if customer is not None:
        if not getattr(customer, 'is_active', False):
            return ''
        verified = customer.get_verified_email()
        if not verified:
            return ''
        if direct_email:
            return direct_email
        return verified
    return direct_email


def _format_variant_summary(item):
    attrs = item.variant_attributes or {}
    if isinstance(attrs, dict) and attrs:
        parts = [f'{k}: {v}' for k, v in attrs.items() if v not in (None, '')]
        if parts:
            return f"{', '.join(parts)} ({item.variant_sku})"
    return item.variant_sku or ''


def _format_pickup_schedule(order):
    date_str = order.pickup_date.strftime('%d %b %Y') if order.pickup_date else 'Not specified'
    time_str = order.pickup_time.strftime('%I:%M %p') if order.pickup_time else 'Not specified'
    return date_str, time_str


def _build_fulfilment_lines(order):
    if order.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
        date_str, time_str = _format_pickup_schedule(order)
        lines = [
            ('Fulfilment Method', 'Store Pickup'),
            (
                'Pickup Location',
                order.pickup_location or 'ISRA MOBILES Store (to be confirmed via mobile)',
            ),
            ('Preferred Pickup Date', date_str),
            ('Preferred Pickup Time', time_str),
        ]
        if (order.pickup_note or '').strip():
            lines.append(('Pickup Note', order.pickup_note.strip()))
        map_url = (getattr(settings, 'STORE_PICKUP_MAP_URL', '') or '').strip()
        if map_url:
            lines.append(('Store Map (Google Maps)', map_url))
        lines.append(('Delivery Charge', 'Rs. 0.00 (Store Pickup)'))
        return lines

    address_parts = [
        ', '.join(p for p in (order.building_details, order.street_locality) if p),
        ', '.join(p for p in (order.area, order.city, order.state) if p),
        f'PIN: {order.pin_code}' if order.pin_code else '',
    ]
    full_address = ' | '.join(part for part in address_parts if part)
    lines = [
        ('Fulfilment Method', 'Home Delivery'),
        ('Delivery Address', full_address or '—'),
    ]
    if (order.delivery_zone_name or '').strip():
        lines.append(('Delivery Zone', order.delivery_zone_name.strip()))
    if order.delivery_charge is not None:
        charge_label = (
            'Rs. 0.00 (Free Delivery)'
            if order.delivery_charge == Decimal('0.00')
            else f'Rs. {order.delivery_charge:.2f}'
        )
        lines.append(('Delivery Charge', charge_label))
    if (order.delivery_instructions or '').strip():
        lines.append(('Delivery Instructions', order.delivery_instructions.strip()))
    return lines


def _render_order_html(*, eyebrow, heading, intro, order, detail_rows, items):
    safe_eyebrow = html.escape(eyebrow)
    safe_heading = html.escape(heading)
    safe_intro = html.escape(intro)

    def _format_html_value(val):
        raw = str(val or '')
        if raw.startswith('https://') or raw.startswith('http://'):
            safe_url = html.escape(raw, quote=True)
            return (
                f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
                'style="color:#0F5C4D;text-decoration:underline;">Open Store Location on Google Maps &#8599;</a>'
            )
        return html.escape(raw)

    rows_html = ''.join(
        f'<tr><td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;color:#525552;font-size:13px;width:40%;">{html.escape(label)}</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;color:#141615;font-size:13px;font-weight:600;">{_format_html_value(value)}</td></tr>'
        for label, value in detail_rows
    )

    items_html = ''.join(
        '<tr>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;font-size:13px;color:#141615;">'
        f'<strong>{html.escape(item.product_name)}</strong><br>'
        f'<span style="color:#6e706c;font-size:12px;">{html.escape(_format_variant_summary(item))}</span>'
        '</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;font-size:13px;text-align:center;">{item.quantity}</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;font-size:13px;text-align:right;font-weight:600;">&#8377;{item.line_subtotal:.2f}</td>'
        '</tr>'
        for item in items
    )

    return (
        '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;padding:24px;background:#ffffff;border:1px solid #e0dcd3;">'
        f'<p style="font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;">{safe_eyebrow}</p>'
        f'<h2 style="margin:0 0 10px;color:#141615;">{safe_heading}</h2>'
        f'<p style="font-size:14px;color:#525552;line-height:1.5;margin:0 0 18px;">{safe_intro}</p>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:20px;background:#faf8f4;border:1px solid #e0dcd3;">'
        f'{rows_html}'
        '</table>'
        '<p style="font-size:12px;letter-spacing:0.08em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;font-weight:700;">Ordered Items</p>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:16px;border:1px solid #e0dcd3;">'
        '<thead><tr style="background:#faf8f4;">'
        '<th style="padding:8px 10px;text-align:left;font-size:12px;color:#525552;border-bottom:1px solid #e0dcd3;">Product</th>'
        '<th style="padding:8px 10px;text-align:center;font-size:12px;color:#525552;border-bottom:1px solid #e0dcd3;">Qty</th>'
        '<th style="padding:8px 10px;text-align:right;font-size:12px;color:#525552;border-bottom:1px solid #e0dcd3;">Subtotal</th>'
        '</tr></thead>'
        f'<tbody>{items_html}</tbody>'
        '</table>'
        f'<p style="font-size:15px;font-weight:700;color:#141615;text-align:right;margin:0;">Final Order Total: &#8377;{order.total:.2f}</p>'
        '</div>'
    )


def _render_order_text(*, heading, intro, detail_rows, items, order):
    lines = [
        heading,
        '=' * len(heading),
        intro,
        '',
        *[f'{label}: {value}' for label, value in detail_rows],
        '',
        'Ordered Items:',
        *[
            f'- {item.product_name} ({_format_variant_summary(item)}) x {item.quantity} = Rs. {item.line_subtotal:.2f}'
            for item in items
        ],
        '',
        f'Final Order Total: Rs. {order.total:.2f}',
    ]
    return '\n'.join(lines)


def build_customer_order_email(order, *, event='order_placed', extra_context=None):
    items = list(order.items.all())
    context = extra_context if isinstance(extra_context, dict) else {}

    detail_rows = [
        ('Order Number', order.order_number),
        ('Order Status', order.get_order_status_display()),
        ('Payment Method', order.get_payment_method_display()),
        ('Payment Status', order.get_payment_status_display()),
        ('Customer Mobile', f'+91 {order.customer_mobile}'),
    ]

    if context.get('submission_ref'):
        detail_rows.append(('Submission Reference', str(context['submission_ref'])))
    if context.get('rejection_reason'):
        detail_rows.append(('Verification Reason', str(context['rejection_reason'])))
    if context.get('customer_note'):
        detail_rows.append(('Status Update Note', str(context['customer_note'])))

    detail_rows.extend(_build_fulfilment_lines(order))

    if event in _CUSTOMER_LIFECYCLE_CONTENT:
        template = _CUSTOMER_LIFECYCLE_CONTENT[event]
        subject = template['subject'].format(order_number=order.order_number)
        heading = template['heading']
        intro = template['intro'].format(
            customer_name=order.customer_name,
            order_number=order.order_number,
        )
        eyebrow = template['eyebrow']
    elif event == 'payment_captured':
        eyebrow = 'ISRA MOBILES // PAYMENT CONFIRMED'
        subject = f'ISRA MOBILES — Payment Confirmed & Order {order.order_number}'
        heading = 'Payment received — your order is confirmed!'
        intro = f'Hi {order.customer_name}, we have confirmed your online payment for order {order.order_number}.'
    else:
        eyebrow = 'ISRA MOBILES // ORDER CONFIRMATION'
        subject = f'ISRA MOBILES — Order Confirmation ({order.order_number})'
        heading = 'Thank you for your order with ISRA MOBILES.'
        intro = (
            f'Hi {order.customer_name}, we have received your order {order.order_number}. '
            'Our team will keep you updated via mobile or account portal.'
        )

    return {
        'subject': subject,
        'text': _render_order_text(
            heading=heading,
            intro=intro,
            detail_rows=detail_rows,
            items=items,
            order=order,
        ),
        'html': _render_order_html(
            eyebrow=eyebrow,
            heading=heading,
            intro=intro,
            order=order,
            detail_rows=detail_rows,
            items=items,
        ),
    }


def build_owner_order_email(order, *, event='order_placed', extra_rows=None):
    items = list(order.items.all())
    is_paid_event = event == 'payment_captured'
    is_utr_event = event == 'upi_utr_submitted'
    is_cancel_event = event == 'order_cancelled'
    is_reconcile_event = event == 'late_payment_reconciliation'

    if is_paid_event:
        eyebrow = 'ISRA MOBILES // PAYMENT PAID ALERT'
        status_tag = 'Online Payment Paid'
        subject = f'[New Order · {status_tag}] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'Payment was verified for order {order.order_number}. '
            'Please review fulfilment details below.'
        )
        heading = f'New order paid ({order.order_number})'
    elif is_utr_event:
        eyebrow = 'ISRA MOBILES // UPI VERIFICATION ALERT'
        status_tag = 'UPI UTR Submitted · Check Merchant App'
        subject = f'[Action Required · {status_tag}] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'Customer {order.customer_name} submitted a UPI reference / UTR for order '
            f'{order.order_number}. Please verify the actual incoming credit of Rs. {order.total:.2f} '
            'in your merchant account before approving in Django Admin.'
        )
        heading = f'UPI UTR verification needed ({order.order_number})'
    elif is_cancel_event:
        eyebrow = 'ISRA MOBILES // ORDER CANCELLED ALERT'
        subject = f'[Order Cancelled] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'Order {order.order_number} for {order.customer_name} was cancelled. '
            'Any active stock reservation has been released.'
        )
        heading = f'Order cancelled ({order.order_number})'
    elif is_reconcile_event:
        eyebrow = 'ISRA MOBILES // URGENT RECONCILIATION ALERT'
        subject = f'[URGENT · Late Payment Reconciliation] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'A late payment confirmation was received for order {order.order_number} AFTER '
            'the order had already expired or been cancelled. Order stays Cancelled and stock stays '
            'Released — please review in Django Admin to handle refund or replacement order.'
        )
        heading = f'Late payment reconciliation required ({order.order_number})'
    elif event == 'payment_outcome_unknown':
        eyebrow = 'ISRA MOBILES // PAYMENT OUTCOME UNKNOWN'
        subject = f'[Check Required · Payment Outcome Unknown] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'Razorpay HTTP communication timed out for order {order.order_number}. '
            'Do not ship or duplicate charges until checking PaymentAttempt / Razorpay Dashboard.'
        )
        heading = f'Payment outcome unknown ({order.order_number})'
    else:
        eyebrow = 'ISRA MOBILES // NEW ORDER ALERT'
        status_tag = order.get_fulfilment_method_display()
        subject = f'[New Order · {status_tag}] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'A new {order.get_fulfilment_method_display().lower()} order was placed by '
            f'{order.customer_name}.'
        )
        heading = f'New order received ({order.order_number})'

    detail_rows = [
        ('Order Number', order.order_number),
        ('Customer Name', order.customer_name),
        ('Customer Mobile', f'+91 {order.customer_mobile}'),
        ('Customer Email', get_customer_order_email(order) or 'Not provided'),
        ('Order Status', order.get_order_status_display()),
        ('Payment Method', order.get_payment_method_display()),
        ('Payment Status', order.get_payment_status_display()),
        *[tuple(row) for row in (extra_rows or [])],
        *_build_fulfilment_lines(order),
    ]

    return {
        'subject': subject,
        'text': _render_order_text(
            heading=heading,
            intro=intro,
            detail_rows=detail_rows,
            items=items,
            order=order,
        ),
        'html': _render_order_html(
            eyebrow=eyebrow,
            heading=heading,
            intro=intro,
            order=order,
            detail_rows=detail_rows,
            items=items,
        ),
    }


def render_order_outbox_email(outbox_entry: EmailOutbox) -> tuple[str, str, str]:
    order = (
        Order.objects
        .select_related('customer')
        .prefetch_related('items')
        .filter(pk=outbox_entry.order_id)
        .first()
    )
    if order is None:
        raise EmailProviderPermanentError('Referenced order record no longer exists.')

    context = outbox_entry.context_data if isinstance(outbox_entry.context_data, dict) else {}
    if outbox_entry.audience == EmailOutbox.Audience.STAFF:
        msg = build_owner_order_email(
            order,
            event=outbox_entry.event_type,
            extra_rows=context.get('extra_rows') or None,
        )
    else:
        msg = build_customer_order_email(
            order,
            event=outbox_entry.event_type,
            extra_context=context,
        )

    return msg['subject'], msg['text'], msg['html']


def queue_order_email_notifications(
    order,
    *,
    event: str = 'order_placed',
    extra_rows=None,
    context_data=None,
    entity_suffix: str = '',
    schedule_on_commit: bool = True,
):
    """
    Create idempotent EmailOutbox entries inside an order/payment transaction
    and schedule external HTTP dispatch strictly on transaction commit.
    """
    if order is None or getattr(order, 'pk', None) is None:
        return []

    source_app = (
        EmailOutbox.SourceApp.PAYMENTS
        if event in PAYMENT_EVENTS
        else EmailOutbox.SourceApp.ORDERS
    )
    source_entity_id = f'order:{order.id}{entity_suffix}'[:80]
    base_context = dict(context_data) if isinstance(context_data, dict) else {}
    if extra_rows:
        base_context['extra_rows'] = [[str(k), str(v)] for k, v in extra_rows]

    queued_ids = []
    customer_email = get_customer_order_email(order)
    if customer_email and event not in CUSTOMER_SUPPRESSED_EVENTS:
        norm_cust = customer_email.strip().lower()
        cust_context = {
            key: value
            for key, value in base_context.items()
            if key != 'extra_rows'
        }
        entry, created = queue_email_outbox_event(
            idempotency_key=f'{source_app}:{source_entity_id}:{event}:customer:{norm_cust}',
            source_app=source_app,
            source_entity_id=source_entity_id,
            event_type=event,
            audience=EmailOutbox.Audience.CUSTOMER,
            recipient_email=norm_cust,
            customer=getattr(order, 'customer', None),
            order=order,
            context_data=cust_context,
        )
        if created or entry.status == EmailOutbox.Status.PENDING:
            queued_ids.append(entry.id)

    if event in OWNER_ALERT_EVENTS:
        for owner_email in get_shop_owner_emails():
            norm_owner = owner_email.strip().lower()
            entry, created = queue_email_outbox_event(
                idempotency_key=f'{source_app}:{source_entity_id}:{event}:staff:{norm_owner}',
                source_app=source_app,
                source_entity_id=source_entity_id,
                event_type=event,
                audience=EmailOutbox.Audience.STAFF,
                recipient_email=norm_owner,
                customer=None,
                order=order,
                context_data=base_context,
            )
            if created or entry.status == EmailOutbox.Status.PENDING:
                queued_ids.append(entry.id)

    if queued_ids and schedule_on_commit:
        transaction.on_commit(lambda ids=list(queued_ids): dispatch_email_outbox_entries(ids))

    return queued_ids


def send_order_emails(order_id, *, event='order_placed', extra_rows=None):
    """Queue and dispatch order emails safely via EmailOutbox."""
    order = (
        Order.objects
        .select_related('customer')
        .prefetch_related('items')
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        return {'customer_sent': False, 'owner_sent_count': 0}

    queued_ids = queue_order_email_notifications(
        order,
        event=event,
        extra_rows=extra_rows,
        schedule_on_commit=False,
    )
    results = dispatch_email_outbox_entries(queued_ids)
    accepted_statuses = (
        EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
        EmailOutbox.Status.DELIVERED,
    )
    customer_sent = any(
        entry is not None
        and entry.audience == EmailOutbox.Audience.CUSTOMER
        and entry.status in accepted_statuses
        for entry in results
    )
    owner_sent_count = sum(
        1
        for entry in results
        if entry is not None
        and entry.audience == EmailOutbox.Audience.STAFF
        and entry.status in accepted_statuses
    )
    return {
        'customer_sent': customer_sent,
        'owner_sent_count': owner_sent_count,
    }
