from decimal import Decimal
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.html import format_html
from payments.models import ManualUPIPayment, PaymentAttempt
from payments.services import (
    PaymentStateError,
    resolve_order_reconciliation,
    validate_refund_evidence,
)
from .lifecycle import (
    get_allowed_next_statuses,
    transition_order_status,
    validate_status_transition,
)
from .models import (
    DeliveryZone,
    Order,
    OrderItem,
    OrderStatusHistory,
    ServiceablePinCode,
)


class ServiceablePinCodeInline(admin.TabularInline):
    model = ServiceablePinCode
    extra = 1
    fields = ('pin_code', 'locality_name', 'is_active', 'updated_at')
    readonly_fields = ('updated_at',)


@admin.register(DeliveryZone)
class DeliveryZoneAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'delivery_charge_display',
        'free_delivery_min_order_display',
        'estimated_delivery_text',
        'active_pin_count',
        'is_active',
        'display_order',
        'updated_at',
    )
    list_filter = ('is_active',)
    search_fields = ('name', 'description', 'pin_codes__pin_code', 'pin_codes__locality_name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('created_at', 'updated_at')
    inlines = [ServiceablePinCodeInline]

    @admin.display(description='Delivery Charge', ordering='delivery_charge')
    def delivery_charge_display(self, obj):
        return f'₹{obj.delivery_charge:,.2f}'

    @admin.display(description='Free Delivery Above', ordering='free_delivery_min_order')
    def free_delivery_min_order_display(self, obj):
        if obj.free_delivery_min_order is None:
            return '—'
        return f'₹{obj.free_delivery_min_order:,.2f}'

    @admin.display(description='Active PINs')
    def active_pin_count(self, obj):
        return obj.pin_codes.filter(is_active=True).count()


@admin.register(ServiceablePinCode)
class ServiceablePinCodeAdmin(admin.ModelAdmin):
    list_display = (
        'pin_code',
        'locality_name',
        'zone',
        'zone_delivery_charge',
        'is_active',
        'updated_at',
    )
    list_filter = ('is_active', 'zone')
    search_fields = ('pin_code', 'locality_name', 'zone__name')
    list_select_related = ('zone',)
    readonly_fields = ('created_at', 'updated_at')

    @admin.display(description='Zone Charge', ordering='zone__delivery_charge')
    def zone_delivery_charge(self, obj):
        return f'₹{obj.zone.delivery_charge:,.2f}'


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    fields = (
        'item_photo',
        'product_name',
        'variant_summary',
        'variant_sku',
        'unit_price',
        'quantity',
        'line_subtotal',
    )
    readonly_fields = fields
    can_delete = False

    @admin.display(description='Photo')
    def item_photo(self, obj):
        if obj and obj.product_image:
            return format_html(
                '<img src="{}" alt="{}" style="width:40px;height:40px;object-fit:contain;border:1px solid #d5d0c5;background:#fff;" />',
                obj.product_image,
                obj.product_name,
            )
        return '—'

    @admin.display(description='Option / Spec')
    def variant_summary(self, obj):
        attrs = obj.variant_attributes if isinstance(obj.variant_attributes, dict) else {}
        parts = [f'{k}: {v}' for k, v in attrs.items() if v not in (None, '')]
        return ', '.join(parts) if parts else 'Standard'

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrderStatusHistoryInline(admin.TabularInline):
    model = OrderStatusHistory
    extra = 0
    fields = (
        'created_at',
        'previous_status',
        'new_status',
        'changed_by',
        'is_customer_visible',
        'note',
    )
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PaymentAttemptInline(admin.TabularInline):
    model = PaymentAttempt
    extra = 0
    fields = (
        'reference',
        'gateway',
        'amount',
        'currency',
        'status',
        'gateway_order_id',
        'gateway_payment_id',
        'verified_via',
        'verified_at',
        'unknown_since',
        'unknown_reason',
        'refund_reference',
        'refund_amount',
        'refund_confirmed_at',
        'failure_reason',
        'created_at',
    )
    readonly_fields = fields
    can_delete = False
    ordering = ('-created_at', '-id')

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ManualUPIPaymentInline(admin.TabularInline):
    model = ManualUPIPayment
    extra = 0
    fields = (
        'reference',
        'utr_number',
        'expected_amount',
        'currency',
        'status',
        'rejection_reason',
        'refund_reference',
        'refund_amount',
        'refund_confirmed_at',
        'reviewed_by',
        'reviewed_at',
        'submitted_at',
    )
    readonly_fields = fields
    can_delete = False
    ordering = ('-submitted_at', '-id')
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrderAdminForm(forms.ModelForm):
    RECONCILIATION_DECISION_CHOICES = (
        ('', '— Keep reconciliation status unchanged —'),
        ('refunded', 'Resolve Late Payment: Refunded to customer (order stays Cancelled; stock Released)'),
        ('reordered', 'Resolve Late Payment: Handled via replacement order (order stays Cancelled; stock Released)'),
    )

    status_note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2}),
        label='Update Note for Customer / Team',
        help_text='Optional message added to order tracking when you change Order Status above.',
    )
    status_note_customer_visible = forms.BooleanField(
        required=False,
        initial=True,
        label='Show this note to the customer',
        help_text=(
            'Keep checked so the customer sees this note in My Orders. '
            'Uncheck if this is an internal desk note.'
        ),
    )
    reconciliation_decision = forms.ChoiceField(
        choices=RECONCILIATION_DECISION_CHOICES,
        required=False,
        widget=forms.RadioSelect,
        label='Late Payment Reconciliation Decision',
        help_text='Use only when this cancelled/expired order has a late captured payment needing recovery review.',
    )
    reconciliation_note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2}),
        label='Reconciliation Audit Note (Internal)',
        help_text='Mandatory when resolving late-payment recovery (e.g. refund reason or replacement order number).',
    )
    refund_reference = forms.CharField(
        required=False,
        max_length=120,
        label='Refund Reference / ID',
        help_text=(
            'Mandatory when resolving as Refunded. Razorpay: rfnd_... ID. '
            'Manual UPI: bank refund UTR/reference (must differ from incoming payment/UTR).'
        ),
    )
    refund_amount = forms.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.01'),
        label='Refund Amount (Rs.)',
        help_text='Mandatory when resolving as Refunded (must be > 0 and <= payment amount).',
    )
    refund_confirmed_at = forms.DateTimeField(
        required=False,
        input_formats=[
            '%Y-%m-%dT%H:%M',
            '%Y-%m-%dT%H:%M:%S',
            '%Y-%m-%d %H:%M:%S',
            '%Y-%m-%d %H:%M',
            '%Y-%m-%dT%H:%M:%S%z',
            '%Y-%m-%dT%H:%M:%S.%f%z',
        ],
        label='Refund Confirmed At (YYYY-MM-DD HH:MM)',
        help_text='Mandatory when resolving as Refunded (actual refund confirmation timestamp; cannot be in the future).',
    )

    class Meta:
        model = Order
        fields = (
            'order_status',
            'building_details',
            'street_locality',
            'area',
            'city',
            'state',
            'pin_code',
            'delivery_instructions',
        )
        labels = {
            'order_status': 'Order Status (Select Next Step)',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            if 'order_status' in self.fields:
                current = self.instance.order_status
                allowed_codes = [current]
                for next_status in get_allowed_next_statuses(self.instance):
                    if next_status not in allowed_codes:
                        allowed_codes.append(next_status)
                self.fields['order_status'].choices = [
                    (code, Order.OrderStatus(code).label) for code in allowed_codes
                ]

            has_recovery = (
                self.instance.payment_attempts.filter(status=PaymentAttempt.Status.NEEDS_RECOVERY).exists()
                or self.instance.manual_upi_payments.filter(status=ManualUPIPayment.Status.NEEDS_RECOVERY).exists()
            )
            if not has_recovery and 'reconciliation_decision' in self.fields:
                self.fields['reconciliation_decision'].choices = (
                    ('', 'No late-payment reconciliation pending'),
                )

    def clean(self):
        cleaned_data = super().clean()
        if not self.instance or not self.instance.pk:
            return cleaned_data

        original = Order.objects.get(pk=self.instance.pk)
        new_status = cleaned_data.get('order_status')
        note = (cleaned_data.get('status_note') or '').strip()
        rec_decision = (cleaned_data.get('reconciliation_decision') or '').strip()
        rec_note = (cleaned_data.get('reconciliation_note') or '').strip()

        if new_status and new_status != original.order_status:
            try:
                validate_status_transition(original, new_status)
            except DjangoValidationError as exc:
                self.add_error('order_status', exc)
        elif note:
            self.add_error(
                'status_note',
                'Select a new order status to attach a status update note.',
            )

        if rec_decision:
            recovery_attempts = list(
                original.payment_attempts.filter(status=PaymentAttempt.Status.NEEDS_RECOVERY)
            )
            recovery_upis = list(
                original.manual_upi_payments.filter(status=ManualUPIPayment.Status.NEEDS_RECOVERY)
            )
            if not recovery_attempts and not recovery_upis:
                self.add_error(
                    'reconciliation_decision',
                    'This order does not have any pending late-payment reconciliation.',
                )
            elif not rec_note:
                self.add_error(
                    'reconciliation_note',
                    'Enter an internal audit note explaining the refund or replacement resolution.',
                )
            elif rec_decision == 'refunded':
                refund_ref = (cleaned_data.get('refund_reference') or '').strip()
                refund_amt = cleaned_data.get('refund_amount')
                refund_ts = cleaned_data.get('refund_confirmed_at')
                try:
                    for attempt in recovery_attempts:
                        validate_refund_evidence(
                            is_razorpay=True,
                            expected_amount=attempt.amount,
                            existing_refs=(
                                attempt.gateway_payment_id,
                                attempt.gateway_order_id,
                                attempt.reference,
                                original.order_number,
                            ),
                            refund_reference=refund_ref,
                            refund_amount=refund_amt,
                            refund_confirmed_at=refund_ts,
                        )
                    for upi in recovery_upis:
                        validate_refund_evidence(
                            is_razorpay=False,
                            expected_amount=upi.expected_amount,
                            existing_refs=(
                                upi.utr_number,
                                upi.reference,
                                original.order_number,
                            ),
                            refund_reference=refund_ref,
                            refund_amount=refund_amt,
                            refund_confirmed_at=refund_ts,
                        )
                except DjangoValidationError as exc:
                    self.add_error(None, exc)
            else:
                if (
                    (cleaned_data.get('refund_reference') or '').strip()
                    or cleaned_data.get('refund_amount') is not None
                    or cleaned_data.get('refund_confirmed_at') is not None
                ):
                    self.add_error(
                        None,
                        'Structured refund fields only apply when resolving as Refunded to customer.',
                    )
        elif rec_note:
            self.add_error(
                'reconciliation_decision',
                'Select a Late Payment Reconciliation Decision above when adding a reconciliation note.',
            )
        elif (
            (cleaned_data.get('refund_reference') or '').strip()
            or cleaned_data.get('refund_amount') is not None
            or cleaned_data.get('refund_confirmed_at') is not None
        ):
            self.add_error(
                'reconciliation_decision',
                'Select "Resolve Late Payment: Refunded to customer" when supplying refund details.',
            )

        return cleaned_data


class LatePaymentReconciliationFilter(admin.SimpleListFilter):
    title = 'Late payment reconciliation'
    parameter_name = 'reconciliation'

    def lookups(self, request, model_admin):
        return (
            ('needs_recovery', 'Needs Late Payment Reconciliation'),
            ('resolved', 'Late Payment Recovery Resolved'),
            ('unknown_outcome', 'Payment Outcome Unknown (Check Gateway)'),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == 'needs_recovery':
            return queryset.filter(
                Q(payment_attempts__status=PaymentAttempt.Status.NEEDS_RECOVERY)
                | Q(manual_upi_payments__status=ManualUPIPayment.Status.NEEDS_RECOVERY)
            ).distinct()
        if val == 'resolved':
            return queryset.filter(
                Q(payment_attempts__status=PaymentAttempt.Status.RECOVERY_RESOLVED)
                | Q(manual_upi_payments__status=ManualUPIPayment.Status.RECOVERY_RESOLVED)
            ).distinct()
        if val == 'unknown_outcome':
            return queryset.filter(
                payment_attempts__status=PaymentAttempt.Status.UNKNOWN
            ).distinct()
        return queryset


class PendingUPIVerificationFilter(admin.SimpleListFilter):
    title = 'UPI verification queue'
    parameter_name = 'upi_queue'

    def lookups(self, request, model_admin):
        return (
            ('pending_verification', 'UPI UTR Awaiting Verification'),
            ('rejected', 'UPI UTR Rejected (Still Active)'),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == 'pending_verification':
            return queryset.filter(
                manual_upi_payments__status=ManualUPIPayment.Status.PENDING_VERIFICATION
            ).distinct()
        if val == 'rejected':
            return queryset.filter(
                order_status=Order.OrderStatus.PENDING,
                payment_status=Order.PaymentStatus.FAILED,
                manual_upi_payments__status=ManualUPIPayment.Status.REJECTED,
            ).distinct()
        return queryset


class UnpaidExpiryFilter(admin.SimpleListFilter):
    title = 'Unpaid order expiry'
    parameter_name = 'unpaid_expiry'

    def lookups(self, request, model_admin):
        return (
            ('auto_expired', 'Auto-Expired & Cancelled'),
            ('overdue_pending', 'Overdue Unpaid (Pending Expiry Cleanup)'),
        )

    def queryset(self, request, queryset):
        val = self.value()
        if val == 'auto_expired':
            return queryset.filter(expired_at__isnull=False)
        if val == 'overdue_pending':
            return queryset.filter(
                order_status=Order.OrderStatus.PENDING,
                payment_method__in=[
                    Order.PaymentMethod.RAZORPAY,
                    Order.PaymentMethod.UPI_QR,
                ],
                payment_status__in=[
                    Order.PaymentStatus.PENDING,
                    Order.PaymentStatus.FAILED,
                ],
                payment_expires_at__lte=timezone.now(),
            )
        return queryset


def _bulk_transition_orders(modeladmin, request, queryset, *, target_status, default_note):
    moved = 0
    for order in queryset:
        try:
            transition_order_status(
                order,
                target_status,
                changed_by=request.user,
                note=default_note,
                is_customer_visible=True,
            )
            moved += 1
        except DjangoValidationError as exc:
            modeladmin.message_user(
                request,
                f'{order.order_number}: {"; ".join(exc.messages)}',
                level=messages.ERROR,
            )

    if moved:
        modeladmin.message_user(
            request,
            f'Updated {moved} order(s) to {Order.OrderStatus(target_status).label}.',
            level=messages.SUCCESS,
        )


@admin.action(description='Confirm selected order(s)')
def confirm_selected_orders(modeladmin, request, queryset):
    _bulk_transition_orders(
        modeladmin,
        request,
        queryset,
        target_status=Order.OrderStatus.CONFIRMED,
        default_note='Order confirmed by store team.',
    )


@admin.action(description='Mark selected order(s) Processing / Packing')
def mark_selected_orders_processing(modeladmin, request, queryset):
    _bulk_transition_orders(
        modeladmin,
        request,
        queryset,
        target_status=Order.OrderStatus.PROCESSING,
        default_note='Order is being packed and prepared.',
    )


@admin.action(description='Mark selected Store Pickup order(s) Ready for Pickup')
def mark_selected_pickup_ready(modeladmin, request, queryset):
    _bulk_transition_orders(
        modeladmin,
        request,
        queryset,
        target_status=Order.OrderStatus.READY_FOR_PICKUP,
        default_note='Order is ready for pickup at ISRA MOBILES.',
    )


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    form = OrderAdminForm
    list_display = (
        'order_number',
        'customer_name',
        'customer_mobile',
        'fulfilment_summary',
        'order_status_badge',
        'payment_status_badge',
        'payment_window_status',
        'reconciliation_status_badge',
        'total_rupees',
        'created_at',
    )
    list_filter = (
        LatePaymentReconciliationFilter,
        PendingUPIVerificationFilter,
        UnpaidExpiryFilter,
        'order_status',
        'payment_status',
        'payment_method',
        'fulfilment_method',
        'pickup_date',
        'created_at',
    )
    search_fields = ('order_number', 'customer_name', 'customer_mobile', 'customer_email')
    actions = [
        confirm_selected_orders,
        mark_selected_orders_processing,
        mark_selected_pickup_ready,
    ]
    readonly_fields = (
        'order_workflow_guide',
        'customer_fulfilment_summary',
        'order_number',
        'customer',
        'customer_name',
        'customer_mobile',
        'customer_email',
        'fulfilment_method',
        'pickup_location',
        'pickup_date',
        'pickup_time',
        'pickup_note',
        'subtotal',
        'delivery_charge',
        'delivery_zone_name',
        'delivery_zone_snapshot',
        'total',
        'payment_method',
        'payment_status',
        'payment_expires_at',
        'payment_window_status',
        'cancelled_at',
        'expired_at',
        'cancellation_reason',
        'stock_state',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (
            'What To Do Next (Store Owner Guide)',
            {
                'fields': (
                    'order_workflow_guide',
                    'customer_fulfilment_summary',
                )
            },
        ),
        (
            'Order Status & Workflow',
            {
                'fields': (
                    'order_number',
                    'order_status',
                    'status_note',
                    'status_note_customer_visible',
                    'payment_method',
                    'payment_status',
                    'payment_expires_at',
                    'payment_window_status',
                    'cancelled_at',
                    'expired_at',
                    'cancellation_reason',
                    'stock_state',
                    'created_at',
                    'updated_at',
                )
            },
        ),
        (
            'Late Payment Reconciliation (Authorised Staff Only)',
            {
                'fields': (
                    'reconciliation_decision',
                    'reconciliation_note',
                    'refund_reference',
                    'refund_amount',
                    'refund_confirmed_at',
                )
            },
        ),
        (
            'Customer Details',
            {
                'fields': (
                    'customer',
                    'customer_name',
                    'customer_mobile',
                    'customer_email',
                )
            },
        ),
        (
            'Fulfilment & Delivery Address',
            {
                'classes': ('collapse',),
                'fields': (
                    'fulfilment_method',
                    'pickup_location',
                    'pickup_date',
                    'pickup_time',
                    'pickup_note',
                    'building_details',
                    'street_locality',
                    'area',
                    'city',
                    'state',
                    'pin_code',
                    'delivery_zone_name',
                    'delivery_zone_snapshot',
                    'delivery_instructions',
                ),
            },
        ),
        (
            'Server-Calculated Totals',
            {
                'fields': (
                    'subtotal',
                    'delivery_charge',
                    'total',
                )
            },
        ),
    )
    inlines = [
        OrderItemInline,
        ManualUPIPaymentInline,
        PaymentAttemptInline,
        OrderStatusHistoryInline,
    ]

    @admin.display(description='Fulfilment', ordering='fulfilment_method')
    def fulfilment_summary(self, obj):
        if obj.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP and obj.pickup_date:
            time_str = obj.pickup_time.strftime('%I:%M %p') if obj.pickup_time else ''
            return f'Pickup ({obj.pickup_date.strftime("%d %b")} {time_str})'.strip()
        return obj.get_fulfilment_method_display()

    @admin.display(description='Order Status', ordering='order_status')
    def order_status_badge(self, obj):
        colors = {
            Order.OrderStatus.PENDING: '#8f5714',
            Order.OrderStatus.CONFIRMED: '#0F5C4D',
            Order.OrderStatus.PROCESSING: '#0F5C4D',
            Order.OrderStatus.READY_FOR_PICKUP: '#0F5C4D',
            Order.OrderStatus.SHIPPED: '#0F5C4D',
            Order.OrderStatus.DELIVERED: '#2d6a4f',
            Order.OrderStatus.PICKED_UP: '#2d6a4f',
            Order.OrderStatus.CANCELLED: '#a94442',
        }
        return format_html(
            '<span style="color:{};font-weight:600;">{}</span>',
            colors.get(obj.order_status, '#1c1f1e'),
            obj.get_order_status_display(),
        )

    @admin.display(description='Payment', ordering='payment_status')
    def payment_status_badge(self, obj):
        colors = {
            Order.PaymentStatus.PAID: '#2d6a4f',
            Order.PaymentStatus.PENDING_VERIFICATION: '#8f5714',
            Order.PaymentStatus.FAILED: '#a94442',
            Order.PaymentStatus.REFUNDED: '#686868',
        }
        return format_html(
            '<span style="color:{};font-weight:600;">{}</span>',
            colors.get(obj.payment_status, '#525552'),
            obj.get_payment_status_display(),
        )

    @admin.display(description='Total', ordering='total')
    def total_rupees(self, obj):
        return f'₹{obj.total:,.2f}'

    @admin.display(description='Payment Window')
    def payment_window_status(self, obj):
        if obj.payment_status == Order.PaymentStatus.PAID:
            return 'Paid'
        if obj.expired_at:
            return f'Expired ({obj.expired_at.strftime("%d %b %H:%M")})'
        if obj.order_status == Order.OrderStatus.CANCELLED:
            return 'Cancelled'
        if obj.payment_method not in (Order.PaymentMethod.RAZORPAY, Order.PaymentMethod.UPI_QR):
            return 'Legacy COD (No auto-expiry)'
        if not obj.payment_expires_at:
            return '—'
        now = timezone.now()
        if now >= obj.payment_expires_at:
            return 'Window Elapsed (Due)'
        remaining_mins = max(1, int((obj.payment_expires_at - now).total_seconds() // 60))
        return f'{remaining_mins}m left'

    @admin.display(description='Reconciliation')
    def reconciliation_status_badge(self, obj):
        has_rzp_recovery = obj.payment_attempts.filter(status=PaymentAttempt.Status.NEEDS_RECOVERY).exists()
        has_upi_recovery = obj.manual_upi_payments.filter(status=ManualUPIPayment.Status.NEEDS_RECOVERY).exists()
        if has_rzp_recovery or has_upi_recovery:
            return format_html('<span style="color:#a94442;font-weight:700;">Needs Reconciliation</span>')
        has_unknown = obj.payment_attempts.filter(status=PaymentAttempt.Status.UNKNOWN).exists()
        if has_unknown:
            return format_html('<span style="color:#8f5714;font-weight:700;">Outcome Unknown</span>')
        has_pending_upi = obj.manual_upi_payments.filter(status=ManualUPIPayment.Status.PENDING_VERIFICATION).exists()
        if has_pending_upi:
            return format_html('<span style="color:#8f5714;font-weight:600;">Verify UPI UTR</span>')
        has_resolved = (
            obj.payment_attempts.filter(status=PaymentAttempt.Status.RECOVERY_RESOLVED).exists()
            or obj.manual_upi_payments.filter(status=ManualUPIPayment.Status.RECOVERY_RESOLVED).exists()
        )
        if has_resolved:
            return format_html('<span style="color:#0F5C4D;font-weight:600;">Recovery Resolved</span>')
        return '—'

    @admin.display(description='Next Step Guide')
    def order_workflow_guide(self, obj):
        rzp_recovery = obj.payment_attempts.filter(
            status=PaymentAttempt.Status.NEEDS_RECOVERY
        ).first()
        if rzp_recovery:
            return format_html(
                '<strong style="color:#a94442;">Late Online Payment Reconciliation Needed:</strong> Razorpay payment '
                '<strong>{}</strong> (₹{}) was captured AFTER order cancellation/expiry (stock state: <strong>{}</strong>). '
                'Order stays Cancelled and stock must NOT be automatically deducted. Refund in Razorpay Dashboard or create a '
                'replacement order, then record Reconciliation Resolution below.',
                rzp_recovery.gateway_payment_id or rzp_recovery.reference,
                obj.total,
                obj.get_stock_state_display(),
            )

        if obj.payment_method == Order.PaymentMethod.UPI_QR:
            recovery_sub = obj.manual_upi_payments.filter(
                status=ManualUPIPayment.Status.NEEDS_RECOVERY
            ).first()
            if recovery_sub:
                return format_html(
                    '<strong>Late UPI Payment Recovery Needed:</strong> Customer submitted UTR <strong>{}</strong> for <strong>₹{}</strong> '
                    'after this order was cancelled or expired (stock reservation already released). Verify the incoming transfer in your '
                    'PhonePe Business App, then click the Manual UPI Payment row below to mark it Refunded or Re-ordered.',
                    recovery_sub.utr_number,
                    obj.total,
                )

            resolved_sub = obj.manual_upi_payments.filter(
                status=ManualUPIPayment.Status.RECOVERY_RESOLVED
            ).first()
            if obj.order_status == Order.OrderStatus.CANCELLED and resolved_sub:
                return format_html(
                    'Order cancelled · Late UPI recovery resolved for UTR <strong>{}</strong>.',
                    resolved_sub.utr_number,
                )

        if obj.order_status in (
            Order.OrderStatus.DELIVERED,
            Order.OrderStatus.PICKED_UP,
            Order.OrderStatus.CANCELLED,
        ):
            return f'Order complete ({obj.get_order_status_display()}).'

        if (
            obj.payment_method == Order.PaymentMethod.UPI_QR
            and obj.payment_status != Order.PaymentStatus.PAID
        ):
            latest_sub = obj.manual_upi_payments.first()
            if (
                latest_sub
                and latest_sub.status == ManualUPIPayment.Status.PENDING_VERIFICATION
            ):
                return format_html(
                    '<strong>Action needed first:</strong> Customer submitted UTR <strong>{}</strong> for <strong>₹{}</strong>. '
                    'Check your PhonePe Business App, then click the Manual UPI Payment row below to Verify & Mark Paid (or Cancel above).',
                    latest_sub.utr_number,
                    obj.total,
                )
            if latest_sub and latest_sub.status == ManualUPIPayment.Status.REJECTED:
                return format_html(
                    '<strong>Previous UTR rejected ({}):</strong> Waiting for customer to submit a valid UTR for <strong>₹{}</strong>. '
                    'Reserved stock remains held while this order stays active; you can Cancel above to release stock.',
                    latest_sub.utr_number,
                    obj.total,
                )
            return format_html(
                '<strong>Waiting for customer payment:</strong> Customer chose PhonePe QR for <strong>₹{}</strong> '
                'and has not submitted a UTR yet. You can only Cancel this order until payment is verified.',
                obj.total,
            )

        if (
            obj.payment_method == Order.PaymentMethod.RAZORPAY
            and obj.payment_status != Order.PaymentStatus.PAID
        ):
            unknown_attempt = obj.payment_attempts.filter(
                status=PaymentAttempt.Status.UNKNOWN
            ).first()
            if unknown_attempt:
                return format_html(
                    '<strong style="color:#8f5714;">Payment Outcome Unknown:</strong> Razorpay gateway request timed out for '
                    'attempt <strong>{}</strong> (reason: {}). Open <em>Payment attempts</em> and run the '
                    '<em>Check & reconcile UNKNOWN Razorpay payment(s)</em> admin action before cancelling or confirming.',
                    unknown_attempt.reference,
                    unknown_attempt.unknown_reason or 'gateway timeout',
                )
            return 'Online Razorpay payment is not yet Paid. Wait for verified payment or Cancel to release reserved stock.'

        next_labels = ', '.join(
            Order.OrderStatus(code).label for code in get_allowed_next_statuses(obj)
        )
        return format_html(
            'Ready to progress. Choose the next Order Status below (<strong>{}</strong>) and click Save.',
            next_labels or 'None',
        )

    @admin.display(description='Customer & Fulfilment At-a-Glance')
    def customer_fulfilment_summary(self, obj):
        contact = f'{obj.customer_name} · +91 {obj.customer_mobile}'
        if obj.customer_email:
            contact = f'{contact} · {obj.customer_email}'

        if obj.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
            date_str = obj.pickup_date.strftime('%d %b %Y') if obj.pickup_date else 'Not specified'
            time_str = obj.pickup_time.strftime('%I:%M %p') if obj.pickup_time else 'Not specified'
            note_part = f' | Note: {obj.pickup_note}' if obj.pickup_note else ''
            return f'{contact} | Store Pickup on {date_str} at {time_str}{note_part}'

        address = ', '.join(
            p for p in (obj.building_details, obj.street_locality, obj.area, obj.city, obj.state) if p
        )
        return f'{contact} | Deliver to: {address} (PIN: {obj.pin_code})'

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        rec_decision = (form.cleaned_data.get('reconciliation_decision') or '').strip()
        rec_note = (form.cleaned_data.get('reconciliation_note') or '').strip()

        if change and obj.pk:
            original_status = (
                Order.objects
                .values_list('order_status', flat=True)
                .get(pk=obj.pk)
            )
            new_status = form.cleaned_data.get('order_status', original_status)
            if new_status != original_status:
                obj.order_status = original_status
                super().save_model(request, obj, form, change)
                transition_order_status(
                    obj,
                    new_status,
                    changed_by=request.user,
                    note=form.cleaned_data.get('status_note', ''),
                    is_customer_visible=form.cleaned_data.get(
                        'status_note_customer_visible',
                        False,
                    ),
                )
            else:
                super().save_model(request, obj, form, change)

            if rec_decision:
                try:
                    resolved_count, _ = resolve_order_reconciliation(
                        obj,
                        admin_user=request.user,
                        resolution=rec_decision,
                        review_note=rec_note,
                        refund_reference=(form.cleaned_data.get('refund_reference') or '').strip(),
                        refund_amount=form.cleaned_data.get('refund_amount'),
                        refund_confirmed_at=form.cleaned_data.get('refund_confirmed_at'),
                    )
                    obj.refresh_from_db()
                    messages.success(
                        request,
                        f'Late payment reconciliation resolved ({resolved_count} record(s), resolution: {rec_decision}). Released stock remained untouched.',
                    )
                except (PaymentStateError, PermissionDenied, DjangoValidationError) as exc:
                    msg = getattr(exc, 'message', None) or str(exc)
                    messages.error(request, msg)
            return

        super().save_model(request, obj, form, change)
