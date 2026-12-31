from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from catalogue.models import ProductVariant
from core.validators import normalize_indian_mobile, validate_indian_pin_code
from inventory.services import reserve_stock_for_order
from payments.gateway import is_razorpay_configured
from payments.serializers import ManualUPIPaymentSafeSerializer
from payments.services import get_safe_merchant_upi_config, is_upi_qr_configured
from .delivery import calculate_delivery_quote
from .emails import queue_order_email_notifications
from .idempotency import (
    ConflictAPIException,
    acquire_idempotency_transaction_lock,
    compute_order_request_hash,
    hashes_match,
    merge_order_item_requests,
)
from .lifecycle import evaluate_customer_cancellation, get_order_payment_flags
from .models import Order, OrderItem, OrderStatusHistory


class _OrderLifecycleReadFieldsMixin(serializers.Serializer):
    """Reusable customer-safe lifecycle, expiry, and payment-reconciliation read fields."""

    is_expired = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    payment_reconciliation_required = serializers.SerializerMethodField()
    payment_reconciliation_status = serializers.SerializerMethodField()
    payment_outcome_unknown = serializers.SerializerMethodField()

    def get_is_expired(self, obj):
        return bool(getattr(obj, 'expired_at', None))

    def get_can_cancel(self, obj):
        allowed, _, _ = evaluate_customer_cancellation(obj)
        return allowed

    def get_payment_reconciliation_required(self, obj):
        return bool(get_order_payment_flags(obj)['has_unresolved_recovery'])

    def get_payment_reconciliation_status(self, obj):
        flags = get_order_payment_flags(obj)
        if flags['has_unresolved_recovery']:
            return 'pending_review'
        if flags['has_resolved_recovery']:
            return 'resolved'
        return ''

    def get_payment_outcome_unknown(self, obj):
        return bool(get_order_payment_flags(obj)['has_unknown_attempt'])


class OrderCancelInputSerializer(serializers.Serializer):
    reason = serializers.CharField(
        max_length=180,
        required=False,
        allow_blank=True,
        default='',
    )

    def validate_reason(self, value):
        return ' '.join(str(value or '').split())


SHOP_TIMEZONE = ZoneInfo('Asia/Kolkata')


def get_shop_now(now=None):
    current = now if now is not None else timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current, timezone.get_current_timezone())
    return current.astimezone(SHOP_TIMEZONE)


def validate_store_pickup_schedule(pickup_date, pickup_time, now=None):
    """Validate required store pickup date and time in Asia/Kolkata."""
    errors = {}
    shop_now = get_shop_now(now)
    shop_today = shop_now.date()
    shop_current_hm = shop_now.time().replace(second=0, microsecond=0)

    if pickup_date is None:
        errors['pickup_date'] = 'Please select a pickup / store visit date.'
    elif pickup_date < shop_today:
        errors['pickup_date'] = 'Pickup / store visit date cannot be in the past.'

    if pickup_time is None:
        errors['pickup_time'] = 'Please select a preferred store pickup timing.'
    elif pickup_date is not None and pickup_date == shop_today:
        selected_hm = pickup_time.replace(second=0, microsecond=0)
        if selected_hm <= shop_current_hm:
            errors['pickup_time'] = (
                'Selected pickup timing has already passed today (IST). '
                'Please choose an upcoming time.'
            )

    return errors


def resolve_product_image_url(product, request=None):
    images = list(product.images.all())
    if not images:
        return ''

    primary = next((img for img in images if img.is_primary), images[0])
    if not primary.image:
        return ''

    url = primary.image.url
    if request is not None:
        return request.build_absolute_uri(url)
    return url


class OrderItemInputSerializer(serializers.Serializer):
    variant_id = serializers.IntegerField(min_value=1)
    product_id = serializers.IntegerField(min_value=1, required=False)
    quantity = serializers.IntegerField(min_value=1, max_value=99)
    expected_unit_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        allow_null=True,
        default=None,
    )


class OrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = [
            'id',
            'product_id',
            'variant_id',
            'product_name',
            'product_slug',
            'product_image',
            'variant_sku',
            'variant_attributes',
            'unit_price',
            'quantity',
            'line_subtotal',
        ]


class OrderSerializer(_OrderLifecycleReadFieldsMixin, serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    fulfilment_method_display = serializers.CharField(
        source='get_fulfilment_method_display',
        read_only=True,
    )
    order_status_display = serializers.CharField(
        source='get_order_status_display',
        read_only=True,
    )
    payment_status_display = serializers.CharField(
        source='get_payment_status_display',
        read_only=True,
    )
    payment_method_display = serializers.CharField(
        source='get_payment_method_display',
        read_only=True,
    )
    delivery_charge_configured = serializers.SerializerMethodField()
    latest_manual_upi = serializers.SerializerMethodField()
    merchant_upi_qr = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'order_number',
            'customer_name',
            'customer_mobile',
            'customer_email',
            'fulfilment_method',
            'fulfilment_method_display',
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
            'delivery_instructions',
            'subtotal',
            'delivery_charge',
            'delivery_charge_configured',
            'delivery_zone_name',
            'delivery_zone_snapshot',
            'total',
            'order_status',
            'order_status_display',
            'payment_status',
            'payment_status_display',
            'payment_method',
            'payment_method_display',
            'payment_expires_at',
            'is_expired',
            'can_cancel',
            'cancellation_reason',
            'cancelled_at',
            'expired_at',
            'payment_reconciliation_required',
            'payment_reconciliation_status',
            'payment_outcome_unknown',
            'latest_manual_upi',
            'merchant_upi_qr',
            'items',
            'created_at',
        ]

    def get_delivery_charge_configured(self, obj):
        return obj.delivery_charge is not None

    def get_latest_manual_upi(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        submission = obj.manual_upi_payments.first()
        return ManualUPIPaymentSafeSerializer(submission).data if submission is not None else None

    def get_merchant_upi_qr(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        return get_safe_merchant_upi_config(
            request=self.context.get('request'),
            fallback_to_latest=True,
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get('include_guest_token'):
            raw_token = getattr(instance, '_generated_guest_access_token', None)
            if raw_token:
                data['guest_access_token'] = raw_token
        return data


class MyOrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = [
            'product_name',
            'product_slug',
            'product_image',
            'variant_sku',
            'variant_attributes',
            'unit_price',
            'quantity',
            'line_subtotal',
        ]


class MyOrderListSerializer(_OrderLifecycleReadFieldsMixin, serializers.ModelSerializer):
    fulfilment_method_display = serializers.CharField(
        source='get_fulfilment_method_display',
        read_only=True,
    )
    order_status_display = serializers.CharField(
        source='get_order_status_display',
        read_only=True,
    )
    payment_status_display = serializers.CharField(
        source='get_payment_status_display',
        read_only=True,
    )
    payment_method_display = serializers.CharField(
        source='get_payment_method_display',
        read_only=True,
    )
    item_count = serializers.SerializerMethodField()
    item_summary = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'order_number',
            'created_at',
            'order_status',
            'order_status_display',
            'is_expired',
            'can_cancel',
            'payment_status',
            'payment_status_display',
            'payment_reconciliation_required',
            'payment_reconciliation_status',
            'payment_method',
            'payment_method_display',
            'fulfilment_method',
            'fulfilment_method_display',
            'delivery_zone_name',
            'pickup_date',
            'pickup_time',
            'payment_outcome_unknown',
            'total',
            'item_count',
            'item_summary',
        ]

    def get_item_count(self, obj):
        return sum(item.quantity for item in obj.items.all())

    def get_item_summary(self, obj):
        return [
            {
                'product_name': item.product_name,
                'variant_sku': item.variant_sku,
                'variant_attributes': item.variant_attributes,
                'quantity': item.quantity,
                'product_image': item.product_image,
            }
            for item in obj.items.all()
        ]


class CustomerOrderStatusHistorySerializer(serializers.ModelSerializer):
    previous_status_display = serializers.CharField(
        source='get_previous_status_display',
        read_only=True,
    )
    new_status_display = serializers.CharField(
        source='get_new_status_display',
        read_only=True,
    )
    message = serializers.SerializerMethodField()

    class Meta:
        model = OrderStatusHistory
        fields = [
            'previous_status',
            'previous_status_display',
            'new_status',
            'new_status_display',
            'message',
            'created_at',
        ]

    def get_message(self, obj):
        if obj.is_customer_visible and obj.note:
            return obj.note
        return ''


class MyOrderDetailSerializer(_OrderLifecycleReadFieldsMixin, serializers.ModelSerializer):
    items = MyOrderItemSerializer(many=True, read_only=True)
    status_history = CustomerOrderStatusHistorySerializer(many=True, read_only=True)
    fulfilment_method_display = serializers.CharField(
        source='get_fulfilment_method_display',
        read_only=True,
    )
    order_status_display = serializers.CharField(
        source='get_order_status_display',
        read_only=True,
    )
    payment_status_display = serializers.CharField(
        source='get_payment_status_display',
        read_only=True,
    )
    payment_method_display = serializers.CharField(
        source='get_payment_method_display',
        read_only=True,
    )
    delivery_charge_configured = serializers.SerializerMethodField()
    latest_manual_upi = serializers.SerializerMethodField()
    merchant_upi_qr = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'order_number',
            'customer_name',
            'customer_mobile',
            'customer_email',
            'fulfilment_method',
            'fulfilment_method_display',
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
            'delivery_instructions',
            'subtotal',
            'delivery_charge',
            'delivery_charge_configured',
            'delivery_zone_name',
            'delivery_zone_snapshot',
            'total',
            'order_status',
            'order_status_display',
            'payment_status',
            'payment_status_display',
            'payment_method',
            'payment_method_display',
            'payment_expires_at',
            'is_expired',
            'can_cancel',
            'cancellation_reason',
            'cancelled_at',
            'expired_at',
            'payment_reconciliation_required',
            'payment_reconciliation_status',
            'payment_outcome_unknown',
            'latest_manual_upi',
            'merchant_upi_qr',
            'items',
            'status_history',
            'created_at',
        ]

    def get_delivery_charge_configured(self, obj):
        return obj.delivery_charge is not None

    def get_latest_manual_upi(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        submission = obj.manual_upi_payments.first()
        return ManualUPIPaymentSafeSerializer(submission).data if submission is not None else None

    def get_merchant_upi_qr(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        return get_safe_merchant_upi_config(
            request=self.context.get('request'),
            fallback_to_latest=True,
        )


class OrderCreateSerializer(serializers.Serializer):
    customer_name = serializers.CharField(max_length=150)
    customer_mobile = serializers.CharField(max_length=20)
    customer_email = serializers.EmailField(
        required=False,
        allow_blank=True,
        default='',
    )

    fulfilment_method = serializers.ChoiceField(
        choices=Order.FulfilmentMethod.choices,
    )
    payment_method = serializers.ChoiceField(
        choices=Order.PaymentMethod.choices,
        required=True,
    )
    building_details = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        default='',
    )
    street_locality = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        default='',
    )
    area = serializers.CharField(
        max_length=150,
        required=False,
        allow_blank=True,
        default='',
    )
    city = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        default='',
    )
    state = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        default='',
    )
    pin_code = serializers.CharField(
        max_length=10,
        required=False,
        allow_blank=True,
        default='',
    )
    delivery_instructions = serializers.CharField(
        required=False,
        allow_blank=True,
        default='',
    )
    pickup_date = serializers.DateField(
        required=False,
        allow_null=True,
        default=None,
    )
    pickup_time = serializers.TimeField(
        required=False,
        allow_null=True,
        default=None,
    )
    pickup_note = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default='',
    )
    expected_total = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        required=False,
        allow_null=True,
        default=None,
    )

    items = OrderItemInputSerializer(many=True, allow_empty=False)

    def validate_customer_name(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Full name is required.')
        return cleaned

    def validate_customer_mobile(self, value):
        return normalize_indian_mobile(value)

    def validate_customer_email(self, value):
        return value.strip() if value else ''

    def validate_payment_method(self, value):
        if value == Order.PaymentMethod.PAY_ON_DELIVERY:
            raise serializers.ValidationError(
                'Pay on Delivery is no longer available. Please choose Razorpay Online Payment or PhonePe / UPI QR.'
            )
        if value not in (Order.PaymentMethod.RAZORPAY, Order.PaymentMethod.UPI_QR):
            raise serializers.ValidationError(
                'Please select a supported online payment method (Razorpay or PhonePe / UPI QR).'
            )
        if value == Order.PaymentMethod.RAZORPAY and not is_razorpay_configured():
            raise serializers.ValidationError(
                'Online payment is currently unavailable. Please choose another payment method.'
            )
        if value == Order.PaymentMethod.UPI_QR and not is_upi_qr_configured():
            raise serializers.ValidationError(
                'PhonePe / UPI QR payment is currently unavailable. Please choose another payment method.'
            )
        return value

    def _resolve_active_customer(self):
        customer = self.context.get('customer')
        if customer is None:
            request = self.context.get('request')
            user = getattr(request, 'user', None)
            if (
                user is not None
                and getattr(user, 'is_authenticated', False)
                and getattr(user, 'is_active', False)
            ):
                candidate = getattr(user, 'customer', None)
                if candidate is not None and candidate.is_active:
                    customer = candidate
        if (
            customer is None
            or not customer.is_active
            or not customer.user.is_active
        ):
            raise PermissionDenied(
                'An active signed-in customer account is required to place an order.'
            )
        return customer

    def validate(self, attrs):
        authenticated_customer = self._resolve_active_customer()
        fulfilment_method = attrs['fulfilment_method']
        errors = {}

        if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY:
            required_address_fields = {
                'building_details': 'House / building details are required.',
                'street_locality': 'Street / locality is required.',
                'area': 'Area is required.',
                'city': 'City is required.',
                'state': 'State is required.',
            }
            for field_name, message in required_address_fields.items():
                cleaned = attrs.get(field_name, '').strip()
                if not cleaned:
                    errors[field_name] = message
                attrs[field_name] = cleaned

            pin_raw = attrs.get('pin_code', '').strip()
            if not pin_raw:
                errors['pin_code'] = 'PIN code is required.'
            else:
                try:
                    attrs['pin_code'] = validate_indian_pin_code(pin_raw)
                except serializers.ValidationError as exc:
                    errors['pin_code'] = exc.detail[0]

            attrs['delivery_instructions'] = attrs.get(
                'delivery_instructions',
                '',
            ).strip()
            attrs['pickup_date'] = None
            attrs['pickup_time'] = None
            attrs['pickup_note'] = ''
        else:
            for field_name in (
                'building_details',
                'street_locality',
                'area',
                'city',
                'state',
                'pin_code',
                'delivery_instructions',
            ):
                attrs[field_name] = ''

            attrs['pickup_note'] = (attrs.get('pickup_note') or '').strip()
            pickup_date = attrs.get('pickup_date')
            pickup_time = attrs.get('pickup_time')

            is_exact_idempotent_replay = False
            idempotency_key = self.context.get('idempotency_key')
            if idempotency_key:
                existing = Order.objects.filter(
                    customer=authenticated_customer,
                    idempotency_key=idempotency_key,
                ).first()
                if existing is not None:
                    merged_items = merge_order_item_requests(attrs['items'])
                    candidate_hash = compute_order_request_hash(
                        authenticated_customer.pk,
                        attrs,
                        merged_items,
                    )
                    if hashes_match(existing.idempotency_request_hash, candidate_hash):
                        is_exact_idempotent_replay = True
                    else:
                        raise ConflictAPIException({
                            'detail': 'This Idempotency-Key was already used for a different order request.',
                            'code': 'idempotency_conflict',
                        })

            if not is_exact_idempotent_replay:
                errors.update(validate_store_pickup_schedule(pickup_date, pickup_time))

        if errors:
            raise serializers.ValidationError(errors)

        return attrs

    def create(self, validated_data):
        raw_items = validated_data.pop('items')
        request = self.context.get('request')
        authenticated_customer = self._resolve_active_customer()
        idempotency_key = self.context.get('idempotency_key')

        merged_items = merge_order_item_requests(raw_items)
        request_hash = (
            compute_order_request_hash(
                authenticated_customer.pk,
                validated_data,
                merged_items,
            )
            if idempotency_key
            else ''
        )
        expected_total = validated_data.pop('expected_total', None)
        variant_ids = sorted(merged_items.keys())

        with transaction.atomic():
            if idempotency_key:
                acquire_idempotency_transaction_lock(
                    authenticated_customer.pk,
                    idempotency_key,
                )
                existing_order = (
                    Order.objects
                    .filter(
                        customer=authenticated_customer,
                        idempotency_key=idempotency_key,
                    )
                    .prefetch_related('items', 'status_history', 'manual_upi_payments')
                    .first()
                )
                if existing_order is not None:
                    if hashes_match(existing_order.idempotency_request_hash, request_hash):
                        self.context['idempotent_replay'] = True
                        return existing_order
                    raise ConflictAPIException({
                        'detail': 'This Idempotency-Key was already used for a different order request.',
                        'code': 'idempotency_conflict',
                    })

            variants = (
                ProductVariant.objects
                .select_for_update()
                .select_related('product')
                .prefetch_related('product__images')
                .filter(id__in=variant_ids)
                .order_by('id')
            )
            variants_by_id = {variant.id: variant for variant in variants}

            order_items_to_create = []
            subtotal = Decimal('0.00')
            price_changes = []

            for variant_id, item_req in merged_items.items():
                variant = variants_by_id.get(variant_id)
                if (
                    variant is None
                    or not variant.is_active
                    or not variant.product.is_active
                ):
                    raise serializers.ValidationError({
                        'items': (
                            f'Product variant (ID {variant_id}) is no longer '
                            'available or inactive.'
                        )
                    })

                expected_product_id = item_req['product_id']
                if (
                    expected_product_id is not None
                    and variant.product_id != expected_product_id
                ):
                    raise serializers.ValidationError({
                        'items': (
                            f'Variant ID {variant_id} does not belong to '
                            f'product ID {expected_product_id}.'
                        )
                    })

                # Always price items from PostgreSQL, ignoring any client-supplied prices
                unit_price = variant.price.quantize(Decimal('0.01'))
                expected_unit_price = item_req.get('expected_unit_price')
                if (
                    expected_unit_price is not None
                    and expected_unit_price.quantize(Decimal('0.01')) != unit_price
                ):
                    price_changes.append({
                        'product_id': variant.product_id,
                        'variant_id': variant.id,
                        'product_name': variant.product.name,
                        'variant_sku': variant.sku,
                        'expected_unit_price': str(expected_unit_price.quantize(Decimal('0.01'))),
                        'current_unit_price': str(unit_price),
                    })

                quantity = item_req['quantity']
                line_subtotal = (unit_price * quantity).quantize(Decimal('0.01'))
                subtotal += line_subtotal

                order_items_to_create.append(
                    OrderItem(
                        product=variant.product,
                        variant=variant,
                        product_name=variant.product.name,
                        product_slug=variant.product.slug,
                        product_image=resolve_product_image_url(
                            variant.product,
                            request=request,
                        ),
                        variant_sku=variant.sku,
                        variant_attributes=dict(variant.attributes or {}),
                        unit_price=unit_price,
                        quantity=quantity,
                        line_subtotal=line_subtotal,
                    )
                )

            subtotal = subtotal.quantize(Decimal('0.01'))
            fulfilment_method = validated_data['fulfilment_method']

            quote = calculate_delivery_quote(
                fulfilment_method=fulfilment_method,
                pin_code=validated_data.get('pin_code', ''),
                subtotal=subtotal,
            )
            if not quote['serviceable']:
                raise serializers.ValidationError({
                    'pin_code': quote['message'],
                })

            delivery_charge = quote['delivery_charge']
            delivery_zone_name = quote['zone_name']
            delivery_zone_snapshot = quote['snapshot']
            if fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
                pickup_location = getattr(settings, 'STORE_PICKUP_LOCATION', '')
            else:
                pickup_location = ''

            total = (
                subtotal + (delivery_charge or Decimal('0.00'))
            ).quantize(Decimal('0.01'))

            expected_total_decimal = (
                expected_total.quantize(Decimal('0.01'))
                if expected_total is not None
                else None
            )
            if price_changes or (
                expected_total_decimal is not None and expected_total_decimal != total
            ):
                raise ConflictAPIException({
                    'detail': (
                        'Product prices or order total changed before order placement. '
                        'Please review the updated prices and confirm before continuing.'
                    ),
                    'code': 'price_changed',
                    'price_changes': price_changes,
                    'expected_total': (
                        str(expected_total_decimal)
                        if expected_total_decimal is not None
                        else None
                    ),
                    'current_subtotal': str(subtotal),
                    'current_delivery_charge': (
                        str(delivery_charge.quantize(Decimal('0.01')))
                        if delivery_charge is not None
                        else None
                    ),
                    'delivery_zone_name': delivery_zone_name,
                    'current_total': str(total),
                })

            payment_method = validated_data['payment_method']
            if payment_method == Order.PaymentMethod.RAZORPAY:
                payment_expires_at = timezone.now() + timedelta(
                    minutes=getattr(settings, 'UNPAID_ONLINE_ORDER_EXPIRY_MINUTES', 30)
                )
            elif payment_method == Order.PaymentMethod.UPI_QR:
                payment_expires_at = timezone.now() + timedelta(
                    minutes=getattr(settings, 'UNPAID_UPI_QR_ORDER_EXPIRY_MINUTES', 60)
                )
            else:
                payment_expires_at = None

            order = Order(
                customer=authenticated_customer,
                customer_name=validated_data['customer_name'],
                customer_mobile=validated_data['customer_mobile'],
                customer_email=validated_data['customer_email'],
                fulfilment_method=fulfilment_method,
                pickup_location=pickup_location,
                pickup_date=validated_data['pickup_date'],
                pickup_time=validated_data['pickup_time'],
                pickup_note=validated_data['pickup_note'],
                building_details=validated_data['building_details'],
                street_locality=validated_data['street_locality'],
                area=validated_data['area'],
                city=validated_data['city'],
                state=validated_data['state'],
                pin_code=validated_data['pin_code'],
                delivery_instructions=validated_data['delivery_instructions'],
                subtotal=subtotal,
                delivery_charge=delivery_charge,
                delivery_zone_name=delivery_zone_name,
                delivery_zone_snapshot=delivery_zone_snapshot,
                total=total,
                order_status=Order.OrderStatus.PENDING,
                payment_status=Order.PaymentStatus.PENDING,
                payment_method=payment_method,
                payment_expires_at=payment_expires_at,
                idempotency_key=idempotency_key,
                idempotency_request_hash=request_hash,
            )
            order.save()

            for order_item in order_items_to_create:
                order_item.order = order

            OrderItem.objects.bulk_create(order_items_to_create)

            variant_quantities = {
                variant_id: item_req['quantity']
                for variant_id, item_req in merged_items.items()
            }
            try:
                reserve_stock_for_order(
                    order,
                    variant_quantities,
                    variants_by_id=variants_by_id,
                    user=request.user if request is not None else None,
                )
            except DjangoValidationError as exc:
                raise serializers.ValidationError({
                    'items': list(exc.messages),
                })

            OrderStatusHistory.objects.create(
                order=order,
                previous_status='',
                new_status=Order.OrderStatus.PENDING,
                changed_by=None,
                note='Order placed.',
                is_customer_visible=True,
            )

            if payment_method in (
                Order.PaymentMethod.PAY_ON_DELIVERY,
                Order.PaymentMethod.UPI_QR,
            ):
                queue_order_email_notifications(
                    order,
                    event='order_placed',
                )

        self.context['idempotent_replay'] = False
        return order
