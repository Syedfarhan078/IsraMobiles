from decimal import Decimal, InvalidOperation
from django.conf import settings
from rest_framework import generics, status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from customers.security import (
    CustomerSessionAuthentication,
    IsActiveCustomer,
    get_authenticated_customer,
)
from payments.gateway import get_razorpay_mode, is_razorpay_configured
from payments.services import get_safe_merchant_upi_config
from .delivery import are_delivery_zones_configured, calculate_delivery_quote
from .idempotency import parse_idempotency_key
from .lifecycle import OrderCancellationError, cancel_customer_order
from .models import DeliveryZone, Order
from .serializers import (
    MyOrderDetailSerializer,
    MyOrderListSerializer,
    OrderCancelInputSerializer,
    OrderCreateSerializer,
    OrderSerializer,
)
from .throttles import (
    OrderCreateCustomerRateThrottle,
    OrderCreateIPRateThrottle,
)


class MyOrdersPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50

    def get_paginated_response(self, data):
        return Response({
            'count': self.page.paginator.count,
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'page': self.page.number,
            'page_size': self.get_page_size(self.request),
            'total_pages': self.page.paginator.num_pages,
            'results': data,
        })


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def checkout_config(request):
    pickup_location = getattr(settings, 'STORE_PICKUP_LOCATION', '')
    pickup_map_url = getattr(settings, 'STORE_PICKUP_MAP_URL', '')
    online_enabled = is_razorpay_configured()
    upi_qr = get_safe_merchant_upi_config(request=request)
    zones_configured = are_delivery_zones_configured()
    active_zone_count = DeliveryZone.objects.filter(is_active=True).count()
    allowed_payment_methods = []
    if online_enabled:
        allowed_payment_methods.append('razorpay')
    if upi_qr['enabled']:
        allowed_payment_methods.append('upi_qr')

    return Response({
        'store_pickup_location': pickup_location or None,
        'store_pickup_map_url': pickup_map_url or None,
        'store_timezone': 'Asia/Kolkata',
        'pickup_hours_configured': False,
        'delivery_charge': None,
        'delivery_charge_configured': False,
        'delivery_pricing_mode': 'pin_zone',
        'delivery_zones_configured': zones_configured,
        'delivery_zone_count': active_zone_count,
        'online_only_payments': True,
        'allowed_payment_methods': allowed_payment_methods,
        'online_payment_enabled': online_enabled,
        'online_payment_gateway': 'razorpay' if online_enabled else None,
        'online_payment_mode': get_razorpay_mode() if online_enabled else None,
        'payment_currency': getattr(settings, 'RAZORPAY_CURRENCY', 'INR'),
        'upi_qr_enabled': upi_qr['enabled'],
        'upi_qr_merchant_name': upi_qr['merchant_name'],
        'upi_qr_vpa': upi_qr['upi_id'],
        'upi_qr_image_url': upi_qr['qr_image_url'],
        'upi_qr_instructions': upi_qr['instructions'],
    })


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def delivery_quote(request):
    fulfilment_method = (
        request.query_params.get('fulfilment_method')
        or Order.FulfilmentMethod.HOME_DELIVERY
    ).strip()
    if fulfilment_method not in (
        Order.FulfilmentMethod.HOME_DELIVERY,
        Order.FulfilmentMethod.STORE_PICKUP,
    ):
        return Response(
            {'detail': 'Invalid fulfilment_method.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    raw_subtotal = (request.query_params.get('subtotal') or '0').strip()
    try:
        subtotal = Decimal(raw_subtotal).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return Response(
            {'detail': 'Invalid subtotal amount.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if subtotal < Decimal('0.00'):
        return Response(
            {'detail': 'Subtotal cannot be negative.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    pin_code = (request.query_params.get('pin_code') or '').strip()
    quote = calculate_delivery_quote(
        fulfilment_method=fulfilment_method,
        pin_code=pin_code,
        subtotal=subtotal,
    )
    return Response({
        'serviceable': quote['serviceable'],
        'code': quote['code'],
        'message': quote['message'],
        'fulfilment_method': fulfilment_method,
        'pin_code': quote['pin_code'],
        'zone_name': quote['zone_name'],
        'zone_description': quote['zone_description'],
        'estimated_delivery_text': quote['estimated_delivery_text'],
        'delivery_charge': (
            f"{quote['delivery_charge']:.2f}"
            if quote['delivery_charge'] is not None
            else None
        ),
        'base_delivery_charge': (
            f"{quote['base_delivery_charge']:.2f}"
            if quote['base_delivery_charge'] is not None
            else None
        ),
        'free_delivery_applied': quote['free_delivery_applied'],
        'free_delivery_min_order': (
            f"{quote['free_delivery_min_order']:.2f}"
            if quote['free_delivery_min_order'] is not None
            else None
        ),
        'delivery_zones_configured': quote['delivery_zones_configured'],
    })


class OrderCreateAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    throttle_classes = [OrderCreateCustomerRateThrottle, OrderCreateIPRateThrottle]

    def post(self, request):
        customer = get_authenticated_customer(request)
        idempotency_key = parse_idempotency_key(request)
        serializer_context = {
            'request': request,
            'customer': customer,
            'idempotency_key': idempotency_key,
            'idempotent_replay': False,
        }
        serializer = OrderCreateSerializer(
            data=request.data,
            context=serializer_context,
        )
        serializer.is_valid(raise_exception=True)
        order = serializer.save()

        replayed = bool(serializer_context.get('idempotent_replay'))
        response_data = OrderSerializer(
            order,
            context={'request': request, 'include_guest_token': False},
        ).data
        headers = {'X-Idempotent-Replay': 'true'} if replayed else {}
        return Response(
            response_data,
            status=status.HTTP_200_OK if replayed else status.HTTP_201_CREATED,
            headers=headers,
        )


class MyOrderListAPIView(generics.ListAPIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    serializer_class = MyOrderListSerializer
    pagination_class = MyOrdersPagination

    def get_queryset(self):
        customer = get_authenticated_customer(self.request)
        return (
            Order.objects
            .filter(customer=customer)
            .prefetch_related('items', 'payment_attempts', 'manual_upi_payments')
            .order_by('-created_at', '-id')
        )


class MyOrderDetailAPIView(generics.RetrieveAPIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    serializer_class = MyOrderDetailSerializer
    lookup_field = 'order_number'

    def get_queryset(self):
        customer = get_authenticated_customer(self.request)
        return (
            Order.objects
            .filter(customer=customer)
            .prefetch_related(
                'items',
                'status_history',
                'payment_attempts',
                'manual_upi_payments',
            )
        )


class MyOrderCancelAPIView(APIView):
    """Allow an authenticated active customer to cancel their own eligible unpaid order."""

    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    http_method_names = ['post', 'options']

    def post(self, request, order_number):
        customer = get_authenticated_customer(request)
        input_serializer = OrderCancelInputSerializer(data=request.data or {})
        input_serializer.is_valid(raise_exception=True)
        reason = input_serializer.validated_data.get('reason', '')

        try:
            updated_order = cancel_customer_order(
                order_number,
                customer=customer,
                reason=reason,
            )
        except OrderCancellationError as exc:
            error_payload = {
                'detail': exc.message,
                'code': exc.code,
            }
            if exc.order is not None:
                refreshed = (
                    Order.objects
                    .filter(pk=exc.order.pk)
                    .prefetch_related(
                        'items',
                        'status_history',
                        'payment_attempts',
                        'manual_upi_payments',
                    )
                    .first()
                )
                if refreshed is not None:
                    error_payload['order'] = MyOrderDetailSerializer(
                        refreshed,
                        context={'request': request},
                    ).data
            return Response(error_payload, status=exc.status_code)

        if updated_order is None:
            return Response(
                {'detail': 'Order not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        detailed = (
            Order.objects
            .filter(pk=updated_order.pk)
            .prefetch_related(
                'items',
                'status_history',
                'payment_attempts',
                'manual_upi_payments',
            )
            .get()
        )
        return Response(
            {
                'cancelled': True,
                'order': MyOrderDetailSerializer(
                    detailed,
                    context={'request': request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )
