import hashlib
import hmac
import re
import secrets
import uuid
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone


_INDIAN_PIN_REGEX = re.compile(r'^[1-9]\d{5}$')


class DeliveryZone(models.Model):
    """Configurable distance/area delivery pricing tier managed in Django Admin."""

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    description = models.CharField(
        max_length=255,
        blank=True,
        help_text='Optional description (for example: Local nearby area or Outer city limits).',
    )
    delivery_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Delivery charge in INR for PIN codes assigned to this zone (set 0.00 for a free delivery zone).',
    )
    free_delivery_min_order = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Optional minimum item subtotal for free delivery in this zone. Leave blank for flat zone charge.',
    )
    estimated_delivery_text = models.CharField(
        max_length=120,
        blank=True,
        help_text='Optional delivery timeline label shown at checkout when a PIN matches this zone.',
    )
    display_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'delivery_charge', 'name']
        verbose_name = 'Delivery Zone'
        verbose_name_plural = 'Delivery Zones'

    def clean(self):
        errors = {}
        self.name = (self.name or '').strip()
        self.description = (self.description or '').strip()
        self.estimated_delivery_text = (self.estimated_delivery_text or '').strip()
        if not self.name:
            errors['name'] = 'Delivery zone name is required.'
        if self.delivery_charge is not None and self.delivery_charge < Decimal('0.00'):
            errors['delivery_charge'] = 'Delivery charge cannot be negative.'
        if (
            self.free_delivery_min_order is not None
            and self.free_delivery_min_order < Decimal('0.00')
        ):
            errors['free_delivery_min_order'] = (
                'Free delivery threshold cannot be negative.'
            )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.name} (₹{self.delivery_charge:.2f})'


class ServiceablePinCode(models.Model):
    """Maps an Indian 6-digit destination PIN code to a configured DeliveryZone."""

    pin_code = models.CharField(
        max_length=6,
        unique=True,
        db_index=True,
        help_text='Valid 6-digit Indian PIN code (e.g. 560001).',
    )
    zone = models.ForeignKey(
        DeliveryZone,
        on_delete=models.CASCADE,
        related_name='pin_codes',
    )
    locality_name = models.CharField(
        max_length=150,
        blank=True,
        help_text='Optional locality or area label for store administration.',
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['pin_code']
        verbose_name = 'Serviceable PIN Code'
        verbose_name_plural = 'Serviceable PIN Codes'

    def clean(self):
        cleaned = (self.pin_code or '').strip()
        self.pin_code = cleaned
        self.locality_name = (self.locality_name or '').strip()
        if not _INDIAN_PIN_REGEX.fullmatch(cleaned):
            raise ValidationError({
                'pin_code': 'Enter a valid 6-digit Indian PIN code starting with 1-9.',
            })

    def save(self, *args, **kwargs):
        self.pin_code = (self.pin_code or '').strip()
        self.locality_name = (self.locality_name or '').strip()
        super().save(*args, **kwargs)

    def __str__(self):
        area_part = f' · {self.locality_name}' if self.locality_name else ''
        return f'{self.pin_code}{area_part} -> {self.zone.name}'


def generate_order_number():
    date_part = timezone.now().strftime('%Y%m%d')
    for _ in range(10):
        candidate = f'IM-{date_part}-{uuid.uuid4().hex[:6].upper()}'
        if not Order.objects.filter(order_number=candidate).exists():
            return candidate
    return f'IM-{date_part}-{uuid.uuid4().hex[:10].upper()}'


class Order(models.Model):
    class FulfilmentMethod(models.TextChoices):
        HOME_DELIVERY = 'home_delivery', 'Home Delivery'
        STORE_PICKUP = 'store_pickup', 'Store Pickup'

    class OrderStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        CONFIRMED = 'confirmed', 'Confirmed'
        PROCESSING = 'processing', 'Processing'
        READY_FOR_PICKUP = 'ready_for_pickup', 'Ready for Pickup'
        SHIPPED = 'shipped', 'Shipped'
        DELIVERED = 'delivered', 'Delivered'
        PICKED_UP = 'picked_up', 'Picked Up'
        CANCELLED = 'cancelled', 'Cancelled'

    class PaymentStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PENDING_VERIFICATION = 'pending_verification', 'Pending Verification'
        PAID = 'paid', 'Paid'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    class PaymentMethod(models.TextChoices):
        PAY_ON_DELIVERY = 'pay_on_delivery', 'Pay on Delivery / Store Pickup'
        RAZORPAY = 'razorpay', 'Online Payment (Razorpay)'
        UPI_QR = 'upi_qr', 'PhonePe / UPI QR (Manual Verification)'

    class StockState(models.TextChoices):
        NONE = 'none', 'No Inventory Reservation'
        RESERVED = 'reserved', 'Stock Reserved'
        RELEASED = 'released', 'Reservation Released'
        DEDUCTED = 'deducted', 'Stock Deducted'

    order_number = models.CharField(
        max_length=32,
        unique=True,
        editable=False,
    )

    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
    )
    customer_name = models.CharField(max_length=150)
    customer_mobile = models.CharField(max_length=15, db_index=True)
    customer_email = models.EmailField(blank=True)

    fulfilment_method = models.CharField(
        max_length=20,
        choices=FulfilmentMethod.choices,
    )
    pickup_location = models.TextField(blank=True)
    pickup_date = models.DateField(null=True, blank=True)
    pickup_time = models.TimeField(null=True, blank=True)
    pickup_note = models.TextField(blank=True)

    building_details = models.CharField(max_length=200, blank=True)
    street_locality = models.CharField(max_length=200, blank=True)
    area = models.CharField(max_length=150, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    pin_code = models.CharField(max_length=10, blank=True)
    delivery_instructions = models.TextField(blank=True)

    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    delivery_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    delivery_zone_name = models.CharField(
        max_length=120,
        blank=True,
        default='',
    )
    delivery_zone_snapshot = models.JSONField(
        default=dict,
        blank=True,
    )
    total = models.DecimalField(max_digits=10, decimal_places=2)

    order_status = models.CharField(
        max_length=25,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING,
    )
    payment_status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )
    payment_method = models.CharField(
        max_length=25,
        choices=PaymentMethod.choices,
        default=PaymentMethod.RAZORPAY,
    )
    payment_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
    )
    guest_access_token_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
    )
    stock_state = models.CharField(
        max_length=20,
        choices=StockState.choices,
        default=StockState.NONE,
        editable=False,
    )
    idempotency_key = models.CharField(
        max_length=128,
        null=True,
        blank=True,
        editable=False,
    )
    idempotency_request_hash = models.CharField(
        max_length=64,
        blank=True,
        default='',
        editable=False,
    )
    cancellation_reason = models.CharField(
        max_length=255,
        blank=True,
        default='',
    )
    cancelled_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
    )
    expired_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['customer', 'idempotency_key'],
                condition=models.Q(customer__isnull=False, idempotency_key__isnull=False),
                name='orders_unique_customer_idempotency_key',
            ),
        ]

    def set_guest_access_token(self):
        raw_token = secrets.token_urlsafe(32)
        self.guest_access_token_hash = hashlib.sha256(
            raw_token.encode('utf-8')
        ).hexdigest()
        return raw_token

    def verify_guest_access_token(self, raw_token):
        if not self.guest_access_token_hash or not raw_token:
            return False
        candidate_hash = hashlib.sha256(
            str(raw_token).strip().encode('utf-8')
        ).hexdigest()
        return hmac.compare_digest(self.guest_access_token_hash, candidate_hash)

    def save(self, *args, **kwargs):
        if not self.order_number:
            self.order_number = generate_order_number()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.order_number} ({self.customer_name})'


class OrderItem(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='items',
    )
    product = models.ForeignKey(
        'catalogue.Product',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_items',
    )
    variant = models.ForeignKey(
        'catalogue.ProductVariant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_items',
    )

    # Immutable snapshot of product and variant details at order time
    product_name = models.CharField(max_length=200)
    product_slug = models.SlugField(max_length=200, blank=True)
    product_image = models.CharField(max_length=500, blank=True)
    variant_sku = models.CharField(max_length=100)
    variant_attributes = models.JSONField(default=dict, blank=True)

    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField()
    line_subtotal = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.product_name} ({self.variant_sku}) x {self.quantity}'


class OrderStatusHistory(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='status_history',
    )
    previous_status = models.CharField(
        max_length=25,
        choices=Order.OrderStatus.choices,
        blank=True,
    )
    new_status = models.CharField(
        max_length=25,
        choices=Order.OrderStatus.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_status_changes',
    )
    note = models.TextField(blank=True)
    is_customer_visible = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name_plural = 'Order status histories'

    def set_guest_access_token(self):
        raw_token = secrets.token_urlsafe(32)
        self.guest_access_token_hash = hashlib.sha256(
            raw_token.encode('utf-8')
        ).hexdigest()
        return raw_token

    def verify_guest_access_token(self, raw_token):
        if not self.guest_access_token_hash or not raw_token:
            return False
        candidate_hash = hashlib.sha256(
            str(raw_token).strip().encode('utf-8')
        ).hexdigest()
        return hmac.compare_digest(self.guest_access_token_hash, candidate_hash)

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ValueError(
                'OrderStatusHistory entries are append-only and cannot be modified.'
            )
        super().save(*args, **kwargs)

    def __str__(self):
        prev = self.previous_status or 'initial'
        return f'{self.order.order_number}: {prev} -> {self.new_status}'
