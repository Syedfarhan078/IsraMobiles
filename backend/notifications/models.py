from django.db import models
from django.utils import timezone


class Notification(models.Model):
    """Persistent customer-specific in-app notification."""

    class NotificationType(models.TextChoices):
        ORDER_CONFIRMED = 'order_confirmed', 'Order Confirmed'
        ORDER_PROCESSING = 'order_processing', 'Order Processing'
        ORDER_SHIPPED = 'order_shipped', 'Order Shipped'
        ORDER_READY_FOR_PICKUP = 'order_ready_for_pickup', 'Order Ready for Pickup'
        ORDER_DELIVERED = 'order_delivered', 'Order Delivered'
        ORDER_PICKED_UP = 'order_picked_up', 'Order Picked Up'
        ORDER_CANCELLED = 'order_cancelled', 'Order Cancelled'
        PAYMENT_CAPTURED = 'payment_captured', 'Payment Captured'
        PAYMENT_FAILED = 'payment_failed', 'Payment Failed'
        PAYMENT_RECONCILIATION_REQUIRED = (
            'payment_reconciliation_required',
            'Payment Reconciliation Required',
        )
        PAYMENT_OUTCOME_UNKNOWN = (
            'payment_outcome_unknown',
            'Payment Confirmation Pending',
        )

    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    notification_type = models.CharField(
        max_length=40,
        choices=NotificationType.choices,
        db_index=True,
    )
    title = models.CharField(max_length=160)
    message = models.TextField()
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notifications',
    )
    event_key = models.CharField(
        max_length=140,
        unique=True,
        null=True,
        blank=True,
    )
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['customer', '-created_at'],
                name='notif_cust_created_idx',
            ),
            models.Index(
                fields=['customer', 'is_read', '-created_at'],
                name='notif_cust_read_created_idx',
            ),
        ]

    def mark_as_read(self):
        if not self.is_read:
            self.is_read = True
            self.read_at = timezone.now()
            self.save(update_fields=['is_read', 'read_at'])
            return True
        return False

    def __str__(self):
        identity = self.customer.email or self.customer.mobile_number or f'Customer#{self.customer_id}'
        return f'{identity}: {self.title}'


class EmailOutbox(models.Model):
    """
    Unified transactional email outbox tracking queueing, provider acceptance,
    delivery confirmations (via verified webhook), failures, and bounded retries.
    OTP emails remain outside this outbox intentionally.
    """

    class Audience(models.TextChoices):
        CUSTOMER = 'customer', 'Customer'
        STAFF = 'staff', 'Staff'
        SYSTEM = 'system', 'System'

    class SourceApp(models.TextChoices):
        ORDERS = 'orders', 'Orders'
        PAYMENTS = 'payments', 'Payments'
        REPAIRS = 'repairs', 'Repairs'
        NOTIFICATIONS = 'notifications', 'Notifications'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        SENDING = 'sending', 'Sending'
        ACCEPTED_BY_PROVIDER = 'accepted_by_provider', 'Accepted by Provider'
        DELIVERED = 'delivered', 'Delivered'
        FAILED = 'failed', 'Failed'
        UNKNOWN = 'unknown', 'Unknown Outcome'

    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='email_outbox_entries',
    )
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='email_outbox_entries',
    )
    repair_appointment = models.ForeignKey(
        'repairs.RepairAppointment',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='email_outbox_entries',
    )
    repair_log = models.OneToOneField(
        'repairs.RepairNotificationLog',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='email_outbox_entry',
    )
    audience = models.CharField(
        max_length=16,
        choices=Audience.choices,
        db_index=True,
    )
    source_app = models.CharField(
        max_length=24,
        choices=SourceApp.choices,
        db_index=True,
    )
    source_entity_id = models.CharField(max_length=80, db_index=True)
    event_type = models.CharField(max_length=64, db_index=True)
    recipient_email = models.EmailField(max_length=254, db_index=True)
    idempotency_key = models.CharField(max_length=180, unique=True)
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    provider_name = models.CharField(max_length=40, blank=True, default='', db_index=True)
    provider_message_id = models.CharField(max_length=255, blank=True, default='', db_index=True)
    subject = models.CharField(max_length=255, blank=True, default='')
    context_data = models.JSONField(default=dict, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    failure_reason = models.TextField(blank=True, default='')
    provider_accepted_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['status', 'next_retry_at'],
                name='email_outbox_retry_idx',
            ),
            models.Index(
                fields=['source_app', 'source_entity_id', 'event_type'],
                name='email_outbox_source_idx',
            ),
            models.Index(
                fields=['provider_name', 'provider_message_id'],
                name='email_outbox_msg_id_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    'source_app',
                    'source_entity_id',
                    'event_type',
                    'audience',
                    'recipient_email',
                ],
                name='email_outbox_unique_event_scope',
            ),
            models.CheckConstraint(
                condition=models.Q(attempt_count__gte=0),
                name='email_outbox_attempts_nonneg',
            ),
        ]

    def __str__(self):
        return (
            f'[{self.source_app}:{self.event_type}] {self.recipient_email} '
            f'({self.status})'
        )


class EmailWebhookEvent(models.Model):
    """Stores deduplicated provider webhook callbacks (e.g. Brevo delivery events)."""

    provider = models.CharField(max_length=40, default='brevo', db_index=True)
    message_id = models.CharField(max_length=255, db_index=True)
    event_type = models.CharField(max_length=64, db_index=True)
    dedup_key = models.CharField(max_length=255, unique=True)
    recipient_email = models.EmailField(max_length=254, blank=True, default='')
    event_timestamp = models.DateTimeField(null=True, blank=True)
    raw_reason = models.TextField(blank=True, default='')
    outbox_entry = models.ForeignKey(
        EmailOutbox,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='webhook_events',
    )
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-received_at', '-id']

    def __str__(self):
        return f'{self.provider}:{self.event_type} ({self.message_id})'
