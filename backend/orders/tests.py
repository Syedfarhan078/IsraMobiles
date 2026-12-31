from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase
from catalogue.models import Brand, Category, Product, ProductVariant
from customers.email_otp import InMemoryEmailOTPProvider
from customers.models import Customer
from inventory.models import Inventory, InventoryMovement
from notifications.models import EmailOutbox
from .admin import OrderAdmin, OrderAdminForm, confirm_selected_orders
from .lifecycle import transition_order_status
from .models import (
    DeliveryZone,
    Order,
    OrderItem,
    OrderStatusHistory,
    ServiceablePinCode,
)
from .throttles import (
    OrderCreateCustomerRateThrottle,
    OrderCreateIPRateThrottle,
)


@override_settings(
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_chk_isra',
    RAZORPAY_KEY_SECRET='rzp_sec_chk_isra',
)
class OrderCheckoutAPITests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(
            name='Smartphones',
            slug='smartphones',
        )
        self.brand = Brand.objects.create(
            name='Samsung',
            slug='samsung',
        )
        self.product = Product.objects.create(
            name='Samsung Galaxy S22',
            slug='samsung-galaxy-s22',
            category=self.category,
            brand=self.brand,
        )
        self.active_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Phantom Black'},
            price=Decimal('25000.00'),
            is_active=True,
        )
        self.second_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-256-GRN',
            attributes={'storage': '256GB', 'colour': 'Green'},
            price=Decimal('29000.00'),
            is_active=True,
        )
        self.inactive_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-512-WHT',
            attributes={'storage': '512GB', 'colour': 'White'},
            price=Decimal('35000.00'),
            is_active=False,
        )
        Inventory.objects.create(
            variant=self.active_variant,
            on_hand_stock=10,
            low_stock_threshold=3,
            is_configured=True,
        )
        Inventory.objects.create(
            variant=self.second_variant,
            on_hand_stock=10,
            low_stock_threshold=3,
            is_configured=True,
        )
        self.local_zone = DeliveryZone.objects.create(
            name='Pune Local Zone',
            slug='chk-pune-local',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(
            pin_code='411001',
            zone=self.local_zone,
            locality_name='Camp',
            is_active=True,
        )
        self.url = reverse('order-create')
        self.customer, _ = Customer.get_or_create_for_email('checkoutbuyer@gmail.com')
        self.client.force_authenticate(user=self.customer.user)

    def test_empty_cart_cannot_create_order(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)

    def test_guest_home_delivery_checkout_and_snapshot_persistence(self):
        payload = {
            'customer_name': 'Amina Khan',
            'customer_mobile': '+91 98765 43210',
            'customer_email': '',
            'fulfilment_method': 'home_delivery',
            'payment_method': 'razorpay',
            'building_details': 'Flat 402, Noor Residency',
            'street_locality': 'MG Road',
            'area': 'Camp',
            'city': 'Pune',
            'state': 'Maharashtra',
            'pin_code': '411001',
            'delivery_instructions': 'Call before delivery',
            'items': [
                {
                    'product_id': self.product.id,
                    'variant_id': self.active_variant.id,
                    'quantity': 2,
                },
                {
                    'product_id': self.product.id,
                    'variant_id': self.second_variant.id,
                    'quantity': 1,
                },
            ],
        }
        response = self.client.post(self.url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.customer_mobile, '9876543210')
        self.assertEqual(order.fulfilment_method, Order.FulfilmentMethod.HOME_DELIVERY)
        self.assertEqual(order.pin_code, '411001')
        self.assertEqual(order.subtotal, Decimal('79000.00'))
        self.assertEqual(order.delivery_charge, Decimal('0.00'))
        self.assertEqual(order.delivery_zone_name, 'Pune Local Zone')
        self.assertEqual(order.total, Decimal('79000.00'))
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(order.items.count(), 2)

        # Updating catalogue price afterward must not alter historical OrderItem snapshot
        self.active_variant.price = Decimal('21000.00')
        self.active_variant.save()
        saved_item = order.items.get(variant=self.active_variant)
        self.assertEqual(saved_item.unit_price, Decimal('25000.00'))
        self.assertEqual(saved_item.line_subtotal, Decimal('50000.00'))
        self.assertEqual(saved_item.product_name, 'Samsung Galaxy S22')
        self.assertEqual(saved_item.variant_sku, 'S22-128-BLK')

    @override_settings(
        STORE_PICKUP_LOCATION='ISRA MOBILES Flagship Store, Test Address',
    )
    def test_store_pickup_checkout_ignores_delivery_fields_and_charges(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Zaid Shaikh',
                'customer_mobile': '09876543210',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                'pickup_time': '14:00',
                'building_details': 'Should be cleared',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.fulfilment_method, Order.FulfilmentMethod.STORE_PICKUP)
        self.assertEqual(order.pickup_location, 'ISRA MOBILES Flagship Store, Test Address')
        self.assertEqual(order.building_details, '')
        self.assertEqual(order.delivery_charge, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('25000.00'))

    def test_configured_delivery_charge_added_on_backend(self):
        outer_zone = DeliveryZone.objects.create(
            name='Mumbai Outer Zone',
            slug='chk-mumbai-outer',
            delivery_charge=Decimal('150.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(
            pin_code='400001',
            zone=outer_zone,
            locality_name='Fort',
            is_active=True,
        )
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Tariq Ali',
                'customer_mobile': '9123456789',
                'fulfilment_method': 'home_delivery',
                'payment_method': 'razorpay',
                'building_details': '12B Park View',
                'street_locality': 'Station Road',
                'area': 'Central',
                'city': 'Mumbai',
                'state': 'Maharashtra',
                'pin_code': '400001',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['delivery_charge'], '150.00')
        self.assertEqual(response.data['delivery_zone_name'], 'Mumbai Outer Zone')
        self.assertEqual(response.data['total'], '25150.00')

    def test_invalid_indian_mobile_number_rejected(self):
        for bad_mobile in ('1234567890', '98765', 'abcdefghij', '5999999999'):
            response = self.client.post(
                self.url,
                {
                    'customer_name': 'Test User',
                    'customer_mobile': bad_mobile,
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                    'pickup_time': '14:00',
                    'items': [
                        {
                            'product_id': self.product.id,
                            'variant_id': self.active_variant.id,
                            'quantity': 1,
                        }
                    ],
                },
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('customer_mobile', response.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_inactive_or_nonexistent_variant_rejected(self):
        for bad_variant_id in (self.inactive_variant.id, 999999):
            response = self.client.post(
                self.url,
                {
                    'customer_name': 'Test User',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                    'pickup_time': '14:00',
                    'items': [
                        {
                            'product_id': self.product.id,
                            'variant_id': bad_variant_id,
                            'quantity': 1,
                        }
                    ],
                },
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)

    def test_tampered_frontend_prices_and_statuses_are_ignored(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Tamper Test',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                'pickup_time': '14:00',
                'subtotal': '1.00',
                'total': '1.00',
                'payment_status': 'paid',
                'order_status': 'completed',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'unit_price': '1.00',
                        'quantity': 2,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.subtotal, Decimal('50000.00'))
        self.assertEqual(order.total, Decimal('50000.00'))
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.items.first().unit_price, Decimal('25000.00'))

    def test_home_delivery_requires_complete_address_and_valid_pin(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Incomplete Address',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'home_delivery',
                'payment_method': 'razorpay',
                'pin_code': '012345',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        for field in ('building_details', 'street_locality', 'area', 'city', 'state', 'pin_code'):
            self.assertIn(field, response.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_config_endpoint_returns_defaults(self):
        response = self.client.get(reverse('orders-config'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data['store_pickup_location'])
        self.assertIsNone(response.data['delivery_charge'])
        self.assertFalse(response.data['delivery_charge_configured'])


class MyOrdersAPITests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.product = Product.objects.create(
            name='Samsung Galaxy S22',
            slug='samsung-galaxy-s22',
            category=self.category,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Phantom Black'},
            price=Decimal('25000.00'),
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        self.list_url = reverse('my-orders-list')

    def _create_order(self, customer, name, mobile, qty=1):
        order = Order.objects.create(
            customer=customer,
            customer_name=name,
            customer_mobile=mobile,
            fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
            building_details='Flat 1',
            street_locality='MG Road',
            area='Camp',
            city='Pune',
            state='Maharashtra',
            pin_code='411001',
            subtotal=Decimal('25000.00') * qty,
            delivery_charge=None,
            total=Decimal('25000.00') * qty,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=self.variant,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.variant.sku,
            variant_attributes=self.variant.attributes,
            unit_price=self.variant.price,
            quantity=qty,
            line_subtotal=self.variant.price * qty,
        )
        return order

    def test_unauthenticated_access_returns_401(self):
        order_a = self._create_order(self.customer_a, 'Customer A', '9876543210')
        self.assertEqual(
            self.client.get(self.list_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        detail_url = reverse(
            'my-orders-detail',
            kwargs={'order_number': order_a.order_number},
        )
        self.assertEqual(
            self.client.get(detail_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_customer_can_view_only_own_orders_and_not_guest_or_other_customers(self):
        order_a1 = self._create_order(self.customer_a, 'Customer A', '9876543210', qty=1)
        order_a2 = self._create_order(self.customer_a, 'Customer A', '9876543210', qty=2)
        order_b = self._create_order(self.customer_b, 'Customer B', '9123456789', qty=1)
        # Historical guest order with same mobile number as Customer A
        guest_same_mobile = self._create_order(None, 'Guest A', '9876543210', qty=1)

        self.client.force_login(self.customer_a.user)

        # Even if client passes spoofed query params, backend uses authenticated customer only
        res = self.client.get(f'{self.list_url}?customer_id={self.customer_b.id}&mobile=9123456789')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 2)

        returned_numbers = [row['order_number'] for row in res.data['results']]
        # Newest first
        self.assertEqual(returned_numbers, [order_a2.order_number, order_a1.order_number])
        self.assertNotIn(order_b.order_number, returned_numbers)
        self.assertNotIn(guest_same_mobile.order_number, returned_numbers)
        # Internal database IDs are not exposed
        self.assertNotIn('id', res.data['results'][0])
        self.assertNotIn('customer', res.data['results'][0])

        # Detail endpoint succeeds for Customer A's order
        detail_a = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order_a1.order_number})
        )
        self.assertEqual(detail_a.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_a.data['order_number'], order_a1.order_number)
        self.assertEqual(len(detail_a.data['items']), 1)
        self.assertNotIn('id', detail_a.data)
        self.assertNotIn('id', detail_a.data['items'][0])

        # Detail endpoint returns 404 for Customer B's order and historical guest order
        detail_b = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order_b.order_number})
        )
        self.assertEqual(detail_b.status_code, status.HTTP_404_NOT_FOUND)

        detail_guest = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': guest_same_mobile.order_number})
        )
        self.assertEqual(detail_guest.status_code, status.HTTP_404_NOT_FOUND)

    def test_my_orders_pagination_works(self):
        orders = [
            self._create_order(self.customer_a, 'Customer A', '9876543210')
            for _ in range(12)
        ]
        self.client.force_login(self.customer_a.user)

        page1 = self.client.get(f'{self.list_url}?page=1')
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(page1.data['count'], 12)
        self.assertEqual(page1.data['total_pages'], 2)
        self.assertEqual(len(page1.data['results']), 10)
        self.assertIsNotNone(page1.data['next'])
        self.assertIsNone(page1.data['previous'])
        self.assertEqual(page1.data['results'][0]['order_number'], orders[-1].order_number)

        page2 = self.client.get(f'{self.list_url}?page=2')
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data['results']), 2)
        self.assertIsNone(page2.data['next'])
        self.assertIsNotNone(page2.data['previous'])
        self.assertEqual(page2.data['results'][-1]['order_number'], orders[0].order_number)

    def test_inactive_customer_cannot_access_order_history(self):
        order_a = self._create_order(self.customer_a, 'Customer A', '9876543210')
        self.client.force_login(self.customer_a.user)

        self.customer_a.is_active = False
        self.customer_a.save()

        list_res = self.client.get(self.list_url)
        self.assertIn(list_res.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        detail_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order_a.order_number})
        )
        self.assertIn(detail_res.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))


class OrderLifecycleAndTrackingTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.product = Product.objects.create(
            name='Samsung Galaxy S22',
            slug='samsung-galaxy-s22',
            category=self.category,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB'},
            price=Decimal('25000.00'),
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            low_stock_threshold=3,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='admin_tester',
            email='admin@example.com',
            password='unused_test_password_123',
        )

    def _create_order(
        self,
        customer=None,
        fulfilment='home_delivery',
        payment_method=Order.PaymentMethod.PAY_ON_DELIVERY,
    ):
        return Order.objects.create(
            customer=customer,
            customer_name='Test Customer',
            customer_mobile='9876543210',
            fulfilment_method=fulfilment,
            payment_method=payment_method,
            building_details='Flat 1' if fulfilment == 'home_delivery' else '',
            street_locality='MG Road' if fulfilment == 'home_delivery' else '',
            area='Camp' if fulfilment == 'home_delivery' else '',
            city='Pune' if fulfilment == 'home_delivery' else '',
            state='Maharashtra' if fulfilment == 'home_delivery' else '',
            pin_code='411001' if fulfilment == 'home_delivery' else '',
            subtotal=Decimal('25000.00'),
            delivery_charge=Decimal('0.00') if fulfilment == 'store_pickup' else None,
            total=Decimal('25000.00'),
        )

    def test_valid_home_delivery_and_store_pickup_lifecycles_and_payment_remains_pending(self):
        delivery_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        for next_status in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
            Order.OrderStatus.DELIVERED,
        ):
            delivery_order, entry = transition_order_status(
                delivery_order,
                next_status,
                changed_by=self.admin_user,
                note=f'Moved to {next_status}',
                is_customer_visible=True,
            )
            self.assertEqual(entry.new_status, next_status)

        self.assertEqual(delivery_order.order_status, Order.OrderStatus.DELIVERED)
        self.assertEqual(delivery_order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(delivery_order.status_history.count(), 4)

        pickup_order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        for next_status in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
            Order.OrderStatus.PICKED_UP,
        ):
            pickup_order, _ = transition_order_status(
                pickup_order,
                next_status,
                changed_by=self.admin_user,
            )

        self.assertEqual(pickup_order.order_status, Order.OrderStatus.PICKED_UP)
        self.assertEqual(pickup_order.payment_status, Order.PaymentStatus.PENDING)

    def test_invalid_transitions_and_fulfilment_mismatches_are_blocked(self):
        delivery_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)

        # Skipping intermediate steps blocked
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.SHIPPED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.DELIVERED)

        # Store-pickup statuses blocked for home delivery
        transition_order_status(delivery_order, Order.OrderStatus.CONFIRMED)
        transition_order_status(delivery_order, Order.OrderStatus.PROCESSING)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.READY_FOR_PICKUP)

        # Home-delivery statuses blocked for store pickup
        pickup_order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        transition_order_status(pickup_order, Order.OrderStatus.CONFIRMED)
        transition_order_status(pickup_order, Order.OrderStatus.PROCESSING)
        with self.assertRaises(ValidationError):
            transition_order_status(pickup_order, Order.OrderStatus.SHIPPED)

        # Backwards and terminal transitions blocked
        transition_order_status(delivery_order, Order.OrderStatus.SHIPPED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.PROCESSING)

        transition_order_status(delivery_order, Order.OrderStatus.DELIVERED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.CANCELLED)

    def test_cancellation_rules_for_delivery_and_pickup(self):
        delivery_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        transition_order_status(delivery_order, Order.OrderStatus.CONFIRMED)
        transition_order_status(delivery_order, Order.OrderStatus.CANCELLED)
        self.assertEqual(delivery_order.order_status, Order.OrderStatus.CANCELLED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.CONFIRMED)

        # Cannot cancel after shipped for home delivery
        shipped_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        for st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
        ):
            transition_order_status(shipped_order, st)
        with self.assertRaises(ValidationError):
            transition_order_status(shipped_order, Order.OrderStatus.CANCELLED)

        # Can cancel from ready_for_pickup before collection
        pickup_order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        for st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
        ):
            transition_order_status(pickup_order, st)
        transition_order_status(pickup_order, Order.OrderStatus.CANCELLED)
        self.assertEqual(pickup_order.order_status, Order.OrderStatus.CANCELLED)

    def test_status_history_is_append_only_and_checkout_creates_initial_history(self):
        self.client.force_login(self.customer_a.user)
        with self.settings(
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_test_hist',
            RAZORPAY_KEY_SECRET='rzp_sec_hist',
        ):
            res = self.client.post(
                reverse('order-create'),
                {
                    'customer_name': 'Amina',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                    'pickup_time': '14:00',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=res.data['order_number'])
        history = list(order.status_history.all())
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].previous_status, '')
        self.assertEqual(history[0].new_status, Order.OrderStatus.PENDING)
        self.assertTrue(history[0].is_customer_visible)

        # Existing history entries cannot be overwritten
        history[0].note = 'Tampered note'
        with self.assertRaises(ValueError):
            history[0].save()

    def test_internal_notes_hidden_from_customer_detail_api_and_customer_cannot_mutate_status(self):
        order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        transition_order_status(
            order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
            note='INTERNAL: Check IMEI sticker before packing.',
            is_customer_visible=False,
        )
        transition_order_status(
            order,
            Order.OrderStatus.PROCESSING,
            changed_by=self.admin_user,
            note='Your smartphone passed QC and is being packed.',
            is_customer_visible=True,
        )

        self.client.force_login(self.customer_a.user)
        detail_url = reverse('my-orders-detail', kwargs={'order_number': order.order_number})
        res = self.client.get(detail_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        history = res.data['status_history']
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['new_status'], 'confirmed')
        self.assertEqual(history[0]['message'], '')
        self.assertNotIn('INTERNAL', str(res.data))
        self.assertNotIn('is_customer_visible', history[0])
        self.assertNotIn('changed_by', history[0])
        self.assertEqual(
            history[1]['message'],
            'Your smartphone passed QC and is being packed.',
        )

        # Customer B cannot access Customer A's order or status history
        self.client.force_login(self.customer_b.user)
        other_res = self.client.get(detail_url)
        self.assertEqual(other_res.status_code, status.HTTP_404_NOT_FOUND)

        # Customer A cannot mutate order status via PATCH/POST
        self.client.force_login(self.customer_a.user)
        patch_res = self.client.patch(
            detail_url,
            {'order_status': 'delivered'},
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_existing_order_without_status_history_and_guest_order_lifecycle(self):
        legacy_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        self.assertEqual(legacy_order.status_history.count(), 0)

        self.client.force_login(self.customer_a.user)
        res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': legacy_order.order_number})
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status_history'], [])
        self.assertEqual(res.data['order_status'], 'pending')

        # Guest order can still transition cleanly and remains excluded from Customer A's My Orders
        guest_order = self._create_order(None, Order.FulfilmentMethod.STORE_PICKUP)
        transition_order_status(
            guest_order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
        )
        self.assertEqual(guest_order.order_status, Order.OrderStatus.CONFIRMED)
        self.assertEqual(guest_order.status_history.count(), 1)
        guest_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': guest_order.order_number})
        )
        self.assertEqual(guest_res.status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_form_restricts_invalid_transitions_and_records_history(self):
        order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        form = OrderAdminForm(instance=order)
        allowed_keys = [choice[0] for choice in form.fields['order_status'].choices]
        self.assertEqual(allowed_keys, ['pending', 'confirmed', 'cancelled'])

        order_admin = OrderAdmin(Order, AdminSite())
        rf = RequestFactory()
        request = rf.post('/admin/orders/order/')
        request.user = self.admin_user

        # Invalid transition rejected by Admin form
        invalid_form = OrderAdminForm(
            data={
                'order_status': 'shipped',
                'payment_status': 'pending',
            },
            instance=order,
        )
        self.assertFalse(invalid_form.is_valid())
        self.assertIn('order_status', invalid_form.errors)

        valid_form = OrderAdminForm(
            data={
                'order_status': 'confirmed',
                'status_note': 'Confirmed at store desk.',
                'status_note_customer_visible': True,
                'payment_status': 'pending',
            },
            instance=order,
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)
        updated_obj = valid_form.save(commit=False)
        order_admin.save_model(request, updated_obj, valid_form, change=True)

        order.refresh_from_db()
        self.assertEqual(order.order_status, 'confirmed')
        entry = order.status_history.get()
        self.assertEqual(entry.changed_by, self.admin_user)
        self.assertEqual(entry.note, 'Confirmed at store desk.')
        self.assertTrue(entry.is_customer_visible)

        # Quick bulk Confirm action succeeds for Pay on Delivery but blocks unpaid UPI QR orders
        unpaid_upi = self._create_order(
            self.customer_a,
            Order.FulfilmentMethod.STORE_PICKUP,
            payment_method=Order.PaymentMethod.UPI_QR,
        )
        pod_pending = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        req_bulk = rf.post('/admin/orders/order/')
        req_bulk.user = self.admin_user
        with patch.object(order_admin, 'message_user'):
            confirm_selected_orders(
                order_admin,
                req_bulk,
                Order.objects.filter(pk__in=[unpaid_upi.pk, pod_pending.pk]),
            )
        unpaid_upi.refresh_from_db()
        pod_pending.refresh_from_db()
        self.assertEqual(unpaid_upi.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(pod_pending.order_status, Order.OrderStatus.CONFIRMED)


@override_settings(
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_sp',
    RAZORPAY_KEY_SECRET='rzp_sec_sp',
)
class StorePickupScheduleAndOrderEmailTests(APITestCase):
    def setUp(self):
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Accessories', slug='accessories')
        self.brand = Brand.objects.create(name='MI', slug='mi')
        self.product = Product.objects.create(
            name='MI Wireless Headphones',
            slug='mi-wireless-headphones',
            category=self.category,
            brand=self.brand,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='MI-HP-BLK',
            attributes={'colour': 'Black'},
            price=Decimal('999.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.order_create_url = reverse('order-create')
        self.customer, _ = Customer.get_or_create_for_email('pickupbuyer@gmail.com')
        self.client.force_authenticate(user=self.customer.user)

    def test_store_pickup_saves_schedule_note_and_rejects_past_date(self):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        tomorrow = timezone.localdate() + timedelta(days=1)

        bad_res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': yesterday,
                'pickup_time': '14:30',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('pickup_date', bad_res.data)

        ok_res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'customer_email': 'amina@gmail.com',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': tomorrow.isoformat(),
                'pickup_time': '15:30',
                'pickup_note': 'Will inspect headphones before leaving.',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ok_res.data['pickup_date'], tomorrow.isoformat())
        self.assertEqual(ok_res.data['pickup_time'], '15:30:00')
        self.assertEqual(ok_res.data['pickup_note'], 'Will inspect headphones before leaving.')

        order = Order.objects.get(order_number=ok_res.data['order_number'])
        self.assertEqual(order.pickup_date, tomorrow)
        self.assertEqual(order.pickup_time, time(15, 30))
        self.assertEqual(order.pickup_note, 'Will inspect headphones before leaving.')

    @override_settings(
        EMAIL_OTP_DELIVERY_BACKEND='in_memory',
        SHOP_OWNER_EMAIL='owner@isramobiles.test',
    )
    def test_store_pickup_order_sends_emails_to_customer_and_shop_owner(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from payments.models import MerchantUPIQRConfig

        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                MerchantUPIQRConfig.objects.create(
                    label='Pickup Email QR',
                    merchant_name='ISRA MOBILES',
                    upi_id='isramobiles@ybl',
                    qr_image=SimpleUploadedFile('sp-qr.png', _PHASE3_TEST_PNG, content_type='image/png'),
                    is_active=True,
                )
                tomorrow = timezone.localdate() + timedelta(days=1)

                with self.captureOnCommitCallbacks(execute=True):
                    res = self.client.post(
                        self.order_create_url,
                        {
                            'customer_name': 'Farhan Ahmed',
                            'customer_mobile': '9876543210',
                            'customer_email': 'customer@gmail.com',
                            'fulfilment_method': 'store_pickup',
                            'payment_method': 'upi_qr',
                            'pickup_date': tomorrow.isoformat(),
                            'pickup_time': '16:45',
                            'pickup_note': 'Coming around 4:45 PM',
                            'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                        },
                        format='json',
                    )

                self.assertEqual(res.status_code, status.HTTP_201_CREATED)
                self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)

                recipients = [entry['to'] for entry in InMemoryEmailOTPProvider.outbox]
                self.assertEqual(recipients, ['customer@gmail.com', 'owner@isramobiles.test'])
                for mail in InMemoryEmailOTPProvider.outbox:
                    self.assertIn(res.data['order_number'], mail['subject'] + mail['text'])
                    self.assertIn('Coming around 4:45 PM', mail['text'])
                    self.assertIn('04:45 PM', mail['text'])
                    self.assertIn('maps.app.goo.gl/PguY9VrjvK2APnUy8', mail['text'])

    def test_checkout_config_exposes_store_pickup_map_url(self):
        cfg_res = self.client.get(reverse('orders-config'))
        self.assertEqual(cfg_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            cfg_res.data['store_pickup_map_url'],
            'https://maps.app.goo.gl/PguY9VrjvK2APnUy8?g_st=ac',
        )

    @override_settings(
        DEBUG=False,
        EMAIL_OTP_DELIVERY_BACKEND='',
        GOOGLE_APPS_SCRIPT_OTP_URL='',
        GOOGLE_APPS_SCRIPT_OTP_SECRET='',
        SHOP_OWNER_EMAIL='owner@isramobiles.test',
    )
    def test_email_provider_failure_never_blocks_order_placement(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Safe Order User',
                    'customer_mobile': '9876543210',
                    'customer_email': 'safe@gmail.com',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': tomorrow.isoformat(),
                    'pickup_time': '11:00',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)


@override_settings(
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner1@isramobiles.test, owner2@isramobiles.test',
    REPAIR_STAFF_EMAIL='',
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_ob',
    RAZORPAY_KEY_SECRET='rzp_sec_ob',
)
class OrderOutboxAndLifecycleEmailTests(APITestCase):
    def setUp(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from payments.models import MerchantUPIQRConfig

        InMemoryEmailOTPProvider.outbox.clear()
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._temp_media.name)
        self._media_override.enable()
        self.addCleanup(self._cleanup_media)
        self.category = Category.objects.create(name='Smartphones', slug='smartphones-outbox')
        self.product = Product.objects.create(
            name='Redmi Note 14',
            slug='redmi-note-14',
            category=self.category,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='RN14-128-BLK',
            attributes={'Storage': '128GB'},
            price=Decimal('19999.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            reserved_stock=0,
        )
        zone = DeliveryZone.objects.create(
            name='Outbox Bengaluru Zone',
            slug='ob-blr-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='560001', zone=zone, is_active=True)
        MerchantUPIQRConfig.objects.create(
            label='Outbox QR',
            merchant_name='ISRA MOBILES',
            upi_id='isramobiles@ybl',
            qr_image=SimpleUploadedFile('ob-qr.png', _PHASE3_TEST_PNG, content_type='image/png'),
            is_active=True,
        )
        self.order_create_url = reverse('order-create')
        self.customer, _ = Customer.get_or_create_for_email('imran@gmail.com')
        self.client.force_authenticate(user=self.customer.user)

    def _cleanup_media(self):
        self._media_override.disable()
        self._temp_media.cleanup()

    def test_order_lifecycle_emails_multi_owner_isolation_and_internal_notes_excluded(self):
        from notifications.models import EmailOutbox
        from orders.emails import queue_order_email_notifications
        from orders.lifecycle import transition_order_status

        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Imran Siddiqui',
                    'customer_mobile': '9876543210',
                    'customer_email': 'imran@gmail.com',
                    'fulfilment_method': 'home_delivery',
                    'payment_method': 'upi_qr',
                    'building_details': 'Flat 401',
                    'street_locality': 'MG Road',
                    'area': 'Camp',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pin_code': '560001',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=res.data['order_number'])
        # Customer + 2 isolated staff outbox records
        placed_rows = EmailOutbox.objects.filter(order=order, event_type='order_placed')
        self.assertEqual(placed_rows.count(), 3)
        self.assertEqual(
            set(placed_rows.values_list('recipient_email', flat=True)),
            {'imran@gmail.com', 'owner1@isramobiles.test', 'owner2@isramobiles.test'},
        )
        self.assertTrue(
            all(row.status == EmailOutbox.Status.ACCEPTED_BY_PROVIDER for row in placed_rows)
        )

        # Duplicate queueing for same order/event must remain strictly idempotent
        dup_ids = queue_order_email_notifications(order, event='order_placed', schedule_on_commit=False)
        self.assertEqual(dup_ids, [])
        self.assertEqual(placed_rows.count(), 3)

        # Walk through confirmed -> processing (no spam) -> shipped -> delivered with internal notes
        Order.objects.filter(pk=order.pk).update(payment_status=Order.PaymentStatus.PAID)
        order.refresh_from_db()
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            transition_order_status(
                order,
                Order.OrderStatus.CONFIRMED,
                note='Internal supplier check XYZ',
                is_customer_visible=False,
            )
            transition_order_status(
                order,
                Order.OrderStatus.PROCESSING,
                note='Internal packing desk note',
                is_customer_visible=False,
            )
            transition_order_status(
                order,
                Order.OrderStatus.SHIPPED,
                note='Dispatched via BlueDart AWB123',
                is_customer_visible=True,
            )
            transition_order_status(
                order,
                Order.OrderStatus.DELIVERED,
                note='Delivered at security gate.',
                is_customer_visible=True,
            )

        subjects = [mail['subject'] for mail in InMemoryEmailOTPProvider.outbox]
        combined_text = '\n'.join(mail['text'] for mail in InMemoryEmailOTPProvider.outbox)
        self.assertEqual(len(subjects), 3)
        self.assertTrue(any('Confirmed' in s for s in subjects))
        self.assertTrue(any('Shipped' in s for s in subjects))
        self.assertTrue(any('Delivered' in s for s in subjects))
        self.assertNotIn('Internal supplier check XYZ', combined_text)
        self.assertIn('Dispatched via BlueDart AWB123', combined_text)

    def test_store_pickup_ready_picked_up_and_manual_cancellation_emails(self):
        InMemoryEmailOTPProvider.outbox.clear()
        tomorrow = timezone.localdate() + timedelta(days=1)

        with self.captureOnCommitCallbacks(execute=True):
            res_pickup = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Zoya Ali',
                    'customer_mobile': '9876543211',
                    'customer_email': 'zoya@gmail.com',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': tomorrow.isoformat(),
                    'pickup_time': '12:00',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
            res_cancel = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Zoya Cancel',
                    'customer_mobile': '9876543212',
                    'customer_email': 'zoyacancel@gmail.com',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': tomorrow.isoformat(),
                    'pickup_time': '13:00',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )

        from orders.lifecycle import transition_order_status

        pickup_order = Order.objects.get(order_number=res_pickup.data['order_number'])
        cancel_order = Order.objects.get(order_number=res_cancel.data['order_number'])
        Order.objects.filter(pk=pickup_order.pk).update(payment_status=Order.PaymentStatus.PAID)
        pickup_order.refresh_from_db()
        InMemoryEmailOTPProvider.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            transition_order_status(pickup_order, Order.OrderStatus.CONFIRMED, is_customer_visible=False)
            transition_order_status(pickup_order, Order.OrderStatus.PROCESSING, is_customer_visible=False)
            transition_order_status(pickup_order, Order.OrderStatus.READY_FOR_PICKUP, is_customer_visible=True, note='Ready at counter 2')
            transition_order_status(pickup_order, Order.OrderStatus.PICKED_UP, is_customer_visible=True)
            transition_order_status(cancel_order, Order.OrderStatus.CANCELLED, is_customer_visible=True, note='Cancelled on request')

        subjects = [m['subject'] for m in InMemoryEmailOTPProvider.outbox]
        self.assertTrue(any('Ready for Store Pickup' in s for s in subjects))
        self.assertTrue(any('Picked Up' in s for s in subjects))
        self.assertTrue(any('Order Cancelled' in s for s in subjects))

    def test_partial_recipient_failure_keeps_other_recipients_succeeded(self):
        from unittest.mock import patch
        from notifications.email_providers import EmailProviderPermanentError, InMemoryEmailProvider
        from notifications.models import EmailOutbox

        orig_send = InMemoryEmailProvider.send_email

        def selective_send(provider_self, **kwargs):
            if kwargs.get('to') == 'owner1@isramobiles.test':
                raise EmailProviderPermanentError('Owner1 mailbox bounced permanently')
            return orig_send(provider_self, **kwargs)

        with patch.object(InMemoryEmailProvider, 'send_email', new=selective_send):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(
                    self.order_create_url,
                    {
                        'customer_name': 'Partial Delivery Check',
                        'customer_mobile': '9876543213',
                        'customer_email': 'partial@gmail.com',
                        'fulfilment_method': 'home_delivery',
                        'payment_method': 'upi_qr',
                        'building_details': '22',
                        'street_locality': 'Church Street',
                        'area': 'Central',
                        'city': 'Bengaluru',
                        'state': 'Karnataka',
                        'pin_code': '560001',
                        'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                    },
                    format='json',
                )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=res.data['order_number'])
        row_owner1 = EmailOutbox.objects.get(order=order, recipient_email='owner1@isramobiles.test')
        row_owner2 = EmailOutbox.objects.get(order=order, recipient_email='owner2@isramobiles.test')
        row_cust = EmailOutbox.objects.get(order=order, recipient_email='partial@gmail.com')
        self.assertEqual(row_owner1.status, EmailOutbox.Status.FAILED)
        self.assertEqual(row_owner2.status, EmailOutbox.Status.ACCEPTED_BY_PROVIDER)
        self.assertEqual(row_cust.status, EmailOutbox.Status.ACCEPTED_BY_PROVIDER)


@override_settings(
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test',
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_p2d',
    RAZORPAY_KEY_SECRET='rzp_sec_p2d',
)
class Phase2DOrderTransactionTests(APITransactionTestCase):
    def setUp(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from payments.models import MerchantUPIQRConfig

        InMemoryEmailOTPProvider.outbox.clear()
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._temp_media.name)
        self._media_override.enable()
        self.addCleanup(self._cleanup_media)
        self.order_create_url = reverse('order-create')
        self.category = Category.objects.create(name='Smartphones', slug='p2d-phones')
        self.brand = Brand.objects.create(name='Apple', slug='p2d-apple')
        self.product = Product.objects.create(
            name='iPhone 16 Pro',
            slug='p2d-iphone-16-pro',
            category=self.category,
            brand=self.brand,
        )
        self.v_in_stock = ProductVariant.objects.create(
            product=self.product,
            sku='P2D-16P-128',
            attributes={'storage': '128GB'},
            price=Decimal('99000.00'),
            is_active=True,
        )
        self.v_out_stock = ProductVariant.objects.create(
            product=self.product,
            sku='P2D-16P-256',
            attributes={'storage': '256GB'},
            price=Decimal('109000.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.v_in_stock, on_hand_stock=2, low_stock_threshold=1, is_configured=True)
        Inventory.objects.create(variant=self.v_out_stock, on_hand_stock=0, low_stock_threshold=1, is_configured=True)
        p2d_zone = DeliveryZone.objects.create(
            name='P2D Bengaluru Zone',
            slug='p2d-blr-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='560001', zone=p2d_zone, is_active=True)
        MerchantUPIQRConfig.objects.create(
            label='P2D QR',
            merchant_name='ISRA MOBILES',
            upi_id='isramobiles@ybl',
            qr_image=SimpleUploadedFile('p2d-qr.png', _PHASE3_TEST_PNG, content_type='image/png'),
            is_active=True,
        )

    def _cleanup_media(self):
        self._media_override.disable()
        self._temp_media.cleanup()

    def test_rolled_back_order_creates_zero_email_outbox_rows_or_dispatches(self):
        from notifications.models import EmailOutbox

        cust, _ = Customer.get_or_create_for_email('rollbackbuyer@gmail.com')
        self.client.force_authenticate(user=cust.user)
        try:
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Rollback Test',
                    'customer_mobile': '9876543210',
                    'customer_email': 'rollback@gmail.com',
                    'fulfilment_method': 'home_delivery',
                    'payment_method': 'razorpay',
                    'building_details': '10',
                    'street_locality': 'MG Road',
                    'area': 'Central',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pin_code': '560001',
                    'items': [
                        {'product_id': self.product.id, 'variant_id': self.v_in_stock.id, 'quantity': 1},
                        {'product_id': self.product.id, 'variant_id': self.v_out_stock.id, 'quantity': 1},
                    ],
                },
                format='json',
            )
        finally:
            self.client.force_authenticate(user=None)
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(EmailOutbox.objects.count(), 0)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)
        self.assertEqual(Inventory.objects.get(variant=self.v_in_stock).reserved_stock, 0)

    def test_unverified_customer_email_does_not_receive_order_emails_when_checkout_email_blank(self):
        from notifications.models import EmailOutbox

        user = get_user_model().objects.create_user(username='p2d_unverified', email='unverified@gmail.com')
        Customer.objects.create(
            user=user,
            email='unverified@gmail.com',
            is_email_verified=False,
            is_active=True,
        )
        self.client.force_authenticate(user=user)
        try:
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Unverified Account Buyer',
                    'customer_mobile': '9876543210',
                    'customer_email': '',
                    'fulfilment_method': 'home_delivery',
                    'payment_method': 'upi_qr',
                    'building_details': '10',
                    'street_locality': 'MG Road',
                    'area': 'Central',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pin_code': '560001',
                    'items': [
                        {'product_id': self.product.id, 'variant_id': self.v_in_stock.id, 'quantity': 1},
                    ],
                },
                format='json',
            )
        finally:
            self.client.force_authenticate(user=None)

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=res.data['order_number'])
        self.assertEqual(EmailOutbox.objects.filter(order=order, recipient_email='unverified@gmail.com').count(), 0)
        self.assertEqual(EmailOutbox.objects.filter(order=order, recipient_email='owner@isramobiles.test').count(), 1)
        sent_to = [m['to'] for m in InMemoryEmailOTPProvider.outbox]
        self.assertNotIn('unverified@gmail.com', sent_to)
        self.assertIn('owner@isramobiles.test', sent_to)


@override_settings(
    GOOGLE_OAUTH_CLIENT_ID='test-client-123.apps.googleusercontent.com',
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test',
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_ma',
    RAZORPAY_KEY_SECRET='rzp_sec_ma',
)
class MandatoryAuthCheckoutTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='mand-auth-phones')
        self.brand = Brand.objects.create(name='OnePlus', slug='mand-auth-oneplus')
        self.product = Product.objects.create(
            name='OnePlus 13',
            slug='mand-auth-oneplus-13',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='OP13-256-BLK',
            attributes={'storage': '256GB'},
            price=Decimal('64999.00'),
            is_active=True,
        )
        self.inventory = Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=5,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.order_create_url = reverse('order-create')
        self.my_orders_url = reverse('my-orders-list')
        self.request_otp_url = reverse('auth-request-otp')
        self.verify_otp_url = reverse('auth-verify-otp')
        self.google_auth_url = reverse('auth-google')
        self.csrf_url = reverse('auth-csrf')

    def _checkout_payload(self, **overrides):
        tomorrow = timezone.localdate() + timedelta(days=1)
        payload = {
            'customer_name': 'Authenticated Buyer',
            'customer_mobile': '9876543210',
            'customer_email': '',
            'fulfilment_method': 'store_pickup',
            'payment_method': 'razorpay',
            'pickup_date': tomorrow.isoformat(),
            'pickup_time': '14:00',
            'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
        }
        payload.update(overrides)
        return payload

    def test_unauthenticated_checkout_is_rejected_and_reserves_no_stock(self):
        from notifications.models import EmailOutbox

        res = self.client.post(self.order_create_url, self._checkout_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(EmailOutbox.objects.count(), 0)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(self.client.get(self.my_orders_url).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_gmail_otp_customer_authenticates_places_order_receives_verified_email_and_sees_my_orders(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from payments.models import MerchantUPIQRConfig

        req_res = self.client.post(self.request_otp_url, {'email': 'otpcheckout@gmail.com'}, format='json')
        self.assertEqual(req_res.status_code, status.HTTP_200_OK)
        otp_code = InMemoryEmailOTPProvider.outbox[-1]['otp_code']
        ver_res = self.client.post(
            self.verify_otp_url,
            {'email': 'otpcheckout@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(ver_res.status_code, status.HTTP_200_OK)

        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                MerchantUPIQRConfig.objects.create(
                    label='Auth Test QR',
                    merchant_name='ISRA MOBILES',
                    upi_id='isramobiles@ybl',
                    qr_image=SimpleUploadedFile('auth-qr.png', _PHASE3_TEST_PNG, content_type='image/png'),
                    is_active=True,
                )
                InMemoryEmailOTPProvider.outbox.clear()
                with self.captureOnCommitCallbacks(execute=True):
                    order_res = self.client.post(
                        self.order_create_url,
                        self._checkout_payload(
                            customer_name='OTP Shopper',
                            customer_email='',
                            payment_method='upi_qr',
                        ),
                        format='json',
                    )
                self.assertEqual(order_res.status_code, status.HTTP_201_CREATED)
                self.assertNotIn('guest_access_token', order_res.data)

                order = Order.objects.get(order_number=order_res.data['order_number'])
                self.assertIsNotNone(order.customer)
                self.assertEqual(order.customer.email, 'otpcheckout@gmail.com')

                # Verified customer email receives confirmation even when form left blank
                recipients = {m['to'] for m in InMemoryEmailOTPProvider.outbox}
                self.assertIn('otpcheckout@gmail.com', recipients)
                self.assertIn('owner@isramobiles.test', recipients)

        list_res = self.client.get(self.my_orders_url)
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual([r['order_number'] for r in list_res.data['results']], [order.order_number])

        detail_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order.order_number})
        )
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data['order_number'], order.order_number)

    def test_google_authenticated_customer_places_order_and_sees_my_orders(self):
        claims = {
            'iss': 'https://accounts.google.com',
            'aud': 'test-client-123.apps.googleusercontent.com',
            'sub': 'google-checkout-sub-77',
            'email': 'googlecheckout@gmail.com',
            'email_verified': True,
            'name': 'Google Shopper',
            'exp': timezone.now().timestamp() + 3600,
        }
        with patch('customers.google_auth.google_id_token.verify_oauth2_token', return_value=claims):
            auth_res = self.client.post(
                self.google_auth_url,
                {'credential': 'valid.google.jwt'},
                format='json',
            )
        self.assertEqual(auth_res.status_code, status.HTTP_200_OK)

        order_res = self.client.post(
            self.order_create_url,
            self._checkout_payload(customer_name='Google Shopper', customer_email='googlecheckout@gmail.com'),
            format='json',
        )
        self.assertEqual(order_res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=order_res.data['order_number'])
        self.assertEqual(order.customer.email, 'googlecheckout@gmail.com')

        detail_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order.order_number})
        )
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data['order_number'], order.order_number)

    def test_inactive_accounts_and_spoofed_customer_ids_and_csrf_enforced(self):
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
        from rest_framework.test import APIClient
        from .serializers import OrderCreateSerializer

        cust_a, _ = Customer.get_or_create_for_email('customera@gmail.com')
        cust_b, _ = Customer.get_or_create_for_email('customerb@gmail.com')

        # 1. Spoofed frontend customer / customer_id is ignored; server session decides owner
        self.client.force_authenticate(user=cust_a.user)
        res = self.client.post(
            self.order_create_url,
            self._checkout_payload(customer=cust_b.id, customer_id=cust_b.id),
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order_a = Order.objects.get(order_number=res.data['order_number'])
        self.assertEqual(order_a.customer_id, cust_a.id)

        # Customer B cannot access Customer A's order
        self.client.force_authenticate(user=cust_b.user)
        self.assertEqual(
            self.client.get(
                reverse('my-orders-detail', kwargs={'order_number': order_a.order_number})
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(
                reverse('payment-order-status', kwargs={'order_number': order_a.order_number})
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # 2. Inactive Customer session and inactive User cannot place orders or fall back to guest
        cust_b.is_active = False
        cust_b.save(update_fields=['is_active'])
        inactive_cust_res = self.client.post(self.order_create_url, self._checkout_payload(), format='json')
        self.assertIn(inactive_cust_res.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        cust_b.is_active = True
        cust_b.save(update_fields=['is_active'])
        cust_b.user.is_active = False
        cust_b.user.save(update_fields=['is_active'])
        inactive_user_res = self.client.post(self.order_create_url, self._checkout_payload(), format='json')
        self.assertIn(inactive_user_res.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
        self.assertEqual(Order.objects.count(), 1)

        # Direct serializer defense-in-depth rejects customer=None
        direct_ser = OrderCreateSerializer(data=self._checkout_payload(), context={'customer': None})
        with self.assertRaises(DRFPermissionDenied):
            direct_ser.is_valid(raise_exception=True)

        # 3. Session + CSRF check on POST /api/orders/
        csrf_client = APIClient(enforce_csrf_checks=True)
        req_res = csrf_client.post(self.request_otp_url, {'email': 'csrfbuyer@gmail.com'}, format='json')
        self.assertEqual(req_res.status_code, status.HTTP_200_OK)
        otp_code = InMemoryEmailOTPProvider.outbox[-1]['otp_code']
        ver_res = csrf_client.post(
            self.verify_otp_url,
            {'email': 'csrfbuyer@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(ver_res.status_code, status.HTTP_200_OK)
        csrf_tok = csrf_client.get(self.csrf_url).data['csrfToken']
        self.assertEqual(
            csrf_client.post(self.order_create_url, self._checkout_payload(), format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        csrf_ok = csrf_client.post(
            self.order_create_url,
            self._checkout_payload(),
            HTTP_X_CSRFTOKEN=csrf_tok,
            format='json',
        )
        self.assertEqual(csrf_ok.status_code, status.HTTP_201_CREATED)

    def test_historical_guest_orders_preserved_and_repair_auth_unchanged(self):
        hist = Order(
            customer=None,
            customer_name='Legacy Guest',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
            subtotal=Decimal('64999.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('64999.00'),
        )
        raw_token = hist.set_guest_access_token()
        hist.save()

        # Status endpoint honors historical guest token while authenticated customer cannot hijack it via My Orders
        self.assertEqual(
            self.client.get(
                reverse('payment-order-status', kwargs={'order_number': hist.order_number}),
                HTTP_X_ORDER_ACCESS_TOKEN=raw_token,
            ).status_code,
            status.HTTP_200_OK,
        )
        cust, _ = Customer.get_or_create_for_email('regular@gmail.com')
        self.client.force_authenticate(user=cust.user)
        self.assertEqual(
            self.client.get(
                reverse('my-orders-detail', kwargs={'order_number': hist.order_number})
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Repair booking endpoint still requires authentication cleanly
        self.client.force_authenticate(user=None)
        self.assertEqual(
            self.client.post(reverse('repair-appointment-list-create'), {}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )


@override_settings(
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test',
    STORE_PICKUP_LOCATION='ISRA MOBILES Repair Studio',
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_rel',
    RAZORPAY_KEY_SECRET='rzp_sec_rel',
)
class OrderCheckoutReliabilityAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='rel-smartphones')
        self.brand = Brand.objects.create(name='OnePlus', slug='rel-oneplus')
        self.product = Product.objects.create(
            name='OnePlus 13R',
            slug='oneplus-13r',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='OP13R-256-BLK',
            attributes={'storage': '256GB', 'colour': 'Black'},
            price=Decimal('39999.00'),
            is_active=True,
        )
        self.alt_variant = ProductVariant.objects.create(
            product=self.product,
            sku='OP13R-512-SIL',
            attributes={'storage': '512GB', 'colour': 'Silver'},
            price=Decimal('44999.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant, on_hand_stock=10, reserved_stock=0)
        Inventory.objects.create(variant=self.alt_variant, on_hand_stock=10, reserved_stock=0)

        self.customer, _ = Customer.get_or_create_for_email('reliable@gmail.com')
        self.other_customer, _ = Customer.get_or_create_for_email('secondbuyer@gmail.com')
        self.zone = DeliveryZone.objects.create(
            name='Rel Pune Zone',
            slug='rel-pune-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='411001', zone=self.zone, is_active=True)
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from payments.models import MerchantUPIQRConfig

        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._temp_media.name)
        self._media_override.enable()
        self.addCleanup(self._cleanup_rel_media)
        MerchantUPIQRConfig.objects.create(
            label='Rel QR',
            merchant_name='ISRA MOBILES',
            upi_id='isramobiles@ybl',
            qr_image=SimpleUploadedFile('rel-qr.png', _PHASE3_TEST_PNG, content_type='image/png'),
            is_active=True,
        )
        self.order_create_url = reverse('order-create')
        self.my_orders_url = reverse('my-orders-list')
        self.config_url = reverse('orders-config')

    def _cleanup_rel_media(self):
        self._media_override.disable()
        self._temp_media.cleanup()

    def tearDown(self):
        cache.clear()

    def _future_ist_date(self, days=1):
        now_ist = timezone.now().astimezone(ZoneInfo('Asia/Kolkata'))
        return (now_ist.date() + timedelta(days=days)).isoformat()

    def _payload(self, **overrides):
        base = {
            'customer_name': 'Amina Khan',
            'customer_mobile': '9876543210',
            'customer_email': 'reliable@gmail.com',
            'fulfilment_method': 'home_delivery',
            'payment_method': 'razorpay',
            'building_details': 'Flat 202',
            'street_locality': 'MG Road',
            'area': 'Camp',
            'city': 'Pune',
            'state': 'Maharashtra',
            'pin_code': '411001',
            'items': [
                {
                    'product_id': self.product.id,
                    'variant_id': self.variant.id,
                    'quantity': 2,
                    'expected_unit_price': '39999.00',
                }
            ],
            'expected_total': '79998.00',
        }
        base.update(overrides)
        return base

    def test_idempotency_same_key_same_payload_returns_original_order_and_single_side_effects(self):
        self.client.force_authenticate(user=self.customer.user)
        headers = {'HTTP_IDEMPOTENCY_KEY': 'chk-idem-same-001'}

        with self.captureOnCommitCallbacks(execute=True):
            first = self.client.post(
                self.order_create_url,
                self._payload(payment_method='upi_qr'),
                format='json',
                **headers,
            )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Order.objects.count(), 1)
        initial_email_count = len(InMemoryEmailOTPProvider.outbox)
        initial_outbox_count = EmailOutbox.objects.count()
        self.assertGreaterEqual(initial_outbox_count, 1)

        # Retry exact logical submission (including formatted mobile equivalent)
        with self.captureOnCommitCallbacks(execute=True):
            replay = self.client.post(
                self.order_create_url,
                self._payload(payment_method='upi_qr', customer_mobile='+91 98765 43210'),
                format='json',
                **headers,
            )
        self.assertEqual(replay.status_code, status.HTTP_200_OK)
        self.assertEqual(replay.headers.get('X-Idempotent-Replay'), 'true')
        self.assertEqual(replay.data['order_number'], first.data['order_number'])
        self.assertEqual(replay.data['total'], first.data['total'])
        self.assertEqual(replay.data['items'], first.data['items'])
        self.assertEqual(Order.objects.count(), 1)

        inv = Inventory.objects.get(variant=self.variant)
        self.assertEqual(inv.reserved_stock, 2)
        self.assertEqual(inv.available_stock, 8)
        self.assertEqual(
            InventoryMovement.objects.filter(
                variant=self.variant,
                movement_type=InventoryMovement.MovementType.RESERVATION,
            ).count(),
            1,
        )
        self.assertEqual(EmailOutbox.objects.count(), initial_outbox_count)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), initial_email_count)

    def test_idempotency_same_key_different_payload_returns_409_conflict(self):
        self.client.force_authenticate(user=self.customer.user)
        headers = {'HTTP_IDEMPOTENCY_KEY': 'chk-idem-conflict-001'}

        first = self.client.post(
            self.order_create_url,
            self._payload(),
            format='json',
            **headers,
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        # Reuse same key with altered quantity or alternate variant -> 409 Conflict
        conflict_qty = self.client.post(
            self.order_create_url,
            self._payload(
                items=[
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': 1,
                        'expected_unit_price': '39999.00',
                    }
                ],
                expected_total='39999.00',
            ),
            format='json',
            **headers,
        )
        self.assertEqual(conflict_qty.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(conflict_qty.data.get('code'), 'idempotency_conflict')
        self.assertEqual(Order.objects.count(), 1)

        # Different key succeeds as a genuinely new order
        second = self.client.post(
            self.order_create_url,
            self._payload(),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-idem-conflict-002',
        )
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(second.data['order_number'], first.data['order_number'])
        self.assertEqual(Order.objects.count(), 2)

    def test_idempotency_is_isolated_per_customer_and_validates_header_and_failed_retry(self):
        self.client.force_authenticate(user=self.customer.user)

        blank_header = self.client.post(
            self.order_create_url,
            self._payload(),
            format='json',
            HTTP_IDEMPOTENCY_KEY='   ',
        )
        self.assertEqual(blank_header.status_code, status.HTTP_400_BAD_REQUEST)

        bad_chars = self.client.post(
            self.order_create_url,
            self._payload(),
            format='json',
            HTTP_IDEMPOTENCY_KEY='bad key with spaces!',
        )
        self.assertEqual(bad_chars.status_code, status.HTTP_400_BAD_REQUEST)

        # First submission fails due to insufficient stock -> no order saved, so fixing allows reuse
        failed_attempt = self.client.post(
            self.order_create_url,
            self._payload(
                items=[
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': 50,
                    }
                ],
                expected_total=None,
            ),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-retry-after-fix',
        )
        self.assertEqual(failed_attempt.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)

        fixed_attempt = self.client.post(
            self.order_create_url,
            self._payload(),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-retry-after-fix',
        )
        self.assertEqual(fixed_attempt.status_code, status.HTTP_201_CREATED)

        # Customer B can independently reuse the exact same header value without colliding
        self.client.force_authenticate(user=self.other_customer.user)
        other_cust_res = self.client.post(
            self.order_create_url,
            self._payload(customer_email='secondbuyer@gmail.com'),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-retry-after-fix',
        )
        self.assertEqual(other_cust_res.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(other_cust_res.data['order_number'], fixed_attempt.data['order_number'])
        self.assertEqual(Order.objects.count(), 2)

    def test_order_creation_throttling_blocks_excess_and_preserves_other_endpoints(self):
        cache.clear()
        self.client.force_authenticate(user=self.customer.user)

        self.assertTrue(OrderCreateCustomerRateThrottle().get_rate())
        self.assertTrue(OrderCreateIPRateThrottle().get_rate())

        with patch.object(OrderCreateCustomerRateThrottle, 'get_rate', return_value='2/minute'):
            r1 = self.client.post(
                self.order_create_url,
                self._payload(),
                format='json',
                HTTP_IDEMPOTENCY_KEY='chk-thr-1',
            )
            r2 = self.client.post(
                self.order_create_url,
                self._payload(),
                format='json',
                HTTP_IDEMPOTENCY_KEY='chk-thr-2',
            )
            r3 = self.client.post(
                self.order_create_url,
                self._payload(),
                format='json',
                HTTP_IDEMPOTENCY_KEY='chk-thr-3',
            )

        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(Order.objects.count(), 2)

        # Unrelated checkout-config and order-history endpoints stay unrestricted
        self.assertEqual(self.client.get(self.config_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(self.my_orders_url).status_code, status.HTTP_200_OK)

    def test_price_mismatch_and_delivery_charge_drift_rejected_with_409_before_reservation(self):
        self.client.force_authenticate(user=self.customer.user)

        stale_price_res = self.client.post(
            self.order_create_url,
            self._payload(
                items=[
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': 1,
                        'expected_unit_price': '34999.00',
                    }
                ],
                expected_total='34999.00',
            ),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-price-stale-1',
        )
        self.assertEqual(stale_price_res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(stale_price_res.data.get('code'), 'price_changed')
        self.assertEqual(stale_price_res.data.get('current_total'), '39999.00')
        self.assertEqual(len(stale_price_res.data.get('price_changes', [])), 1)
        self.assertEqual(stale_price_res.data['price_changes'][0]['expected_unit_price'], '34999.00')
        self.assertEqual(stale_price_res.data['price_changes'][0]['current_unit_price'], '39999.00')
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(EmailOutbox.objects.count(), 0)
        self.assertEqual(Inventory.objects.get(variant=self.variant).reserved_stock, 0)

        # Delivery zone charge drift is also caught cleanly
        self.zone.delivery_charge = Decimal('199.00')
        self.zone.save(update_fields=['delivery_charge', 'updated_at'])
        delivery_drift_res = self.client.post(
            self.order_create_url,
            self._payload(
                items=[
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': 1,
                        'expected_unit_price': '39999.00',
                    }
                ],
                expected_total='39999.00',
            ),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-price-stale-2',
        )
        self.assertEqual(delivery_drift_res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(delivery_drift_res.data.get('code'), 'price_changed')
        self.assertEqual(delivery_drift_res.data.get('current_delivery_charge'), '199.00')
        self.assertEqual(delivery_drift_res.data.get('current_total'), '40198.00')
        self.assertEqual(Order.objects.count(), 0)

        # Confirming updated total places order with backend-calculated total
        confirmed_res = self.client.post(
            self.order_create_url,
            self._payload(
                items=[
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': 1,
                        'expected_unit_price': '39999.00',
                    }
                ],
                expected_total='40198.00',
            ),
            format='json',
            HTTP_IDEMPOTENCY_KEY='chk-price-confirmed-1',
        )
        self.assertEqual(confirmed_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(confirmed_res.data['total'], '40198.00')
        self.zone.delivery_charge = Decimal('0.00')
        self.zone.save(update_fields=['delivery_charge', 'updated_at'])

    def test_store_pickup_ist_timezone_validation_and_home_delivery_independence(self):
        self.client.force_authenticate(user=self.customer.user)

        cfg_res = self.client.get(self.config_url)
        self.assertEqual(cfg_res.status_code, status.HTTP_200_OK)
        self.assertEqual(cfg_res.data.get('store_timezone'), 'Asia/Kolkata')
        self.assertIs(cfg_res.data.get('pickup_hours_configured'), False)

        # Simulate 2026-12-31 18:45 UTC == 2027-01-01 00:15 IST (next day in India!)
        fixed_utc_now = datetime(2026, 12, 31, 18, 45, tzinfo=ZoneInfo('UTC'))

        with patch('orders.serializers.timezone.now', return_value=fixed_utc_now):
            # Date is today in UTC (2026-12-31) but already YESTERDAY in Asia/Kolkata (2027-01-01)
            utc_yesterday_res = self.client.post(
                self.order_create_url,
                self._payload(
                    fulfilment_method='store_pickup',
                    pickup_date='2026-12-31',
                    pickup_time='23:30',
                ),
                format='json',
            )
            self.assertEqual(utc_yesterday_res.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('pickup_date', utc_yesterday_res.data)

            # Same IST day (2027-01-01) with already passed IST time (00:10 or exact minute 00:15) rejected
            for bad_time in ('00:10', '00:15'):
                past_time_res = self.client.post(
                    self.order_create_url,
                    self._payload(
                        fulfilment_method='store_pickup',
                        pickup_date='2027-01-01',
                        pickup_time=bad_time,
                    ),
                    format='json',
                )
                self.assertEqual(past_time_res.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('pickup_time', past_time_res.data)

            # Missing schedule on store_pickup rejected cleanly
            missing_schedule_res = self.client.post(
                self.order_create_url,
                self._payload(
                    fulfilment_method='store_pickup',
                    pickup_date=None,
                    pickup_time=None,
                ),
                format='json',
            )
            self.assertEqual(missing_schedule_res.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('pickup_date', missing_schedule_res.data)
            self.assertIn('pickup_time', missing_schedule_res.data)

            # Valid upcoming IST time on 2027-01-01 succeeds
            valid_pickup_res = self.client.post(
                self.order_create_url,
                self._payload(
                    fulfilment_method='store_pickup',
                    pickup_date='2027-01-01',
                    pickup_time='11:30',
                ),
                format='json',
                HTTP_IDEMPOTENCY_KEY='chk-ist-replay-clock-test',
            )
            self.assertEqual(valid_pickup_res.status_code, status.HTTP_201_CREATED)

        # Even if clock advances past 11:30 IST, an exact idempotent replay STILL returns original 200 OK
        later_utc_now = datetime(2027, 1, 1, 7, 0, tzinfo=ZoneInfo('UTC'))  # 12:30 IST
        with patch('orders.serializers.timezone.now', return_value=later_utc_now):
            replay_after_slot = self.client.post(
                self.order_create_url,
                self._payload(
                    fulfilment_method='store_pickup',
                    pickup_date='2027-01-01',
                    pickup_time='11:30',
                ),
                format='json',
                HTTP_IDEMPOTENCY_KEY='chk-ist-replay-clock-test',
            )
            self.assertEqual(replay_after_slot.status_code, status.HTTP_200_OK)
            self.assertEqual(
                replay_after_slot.data['order_number'],
                valid_pickup_res.data['order_number'],
            )

        # Home delivery orders succeed without any pickup fields
        delivery_res = self.client.post(
            self.order_create_url,
            self._payload(
                fulfilment_method='home_delivery',
                pickup_date='2020-01-01',
                pickup_time='01:00',
            ),
            format='json',
        )
        self.assertEqual(delivery_res.status_code, status.HTTP_201_CREATED)


@override_settings(
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test',
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_ci',
    RAZORPAY_KEY_SECRET='rzp_sec_ci',
)
class OrderIdempotencyConcurrencyTests(APITransactionTestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='conc-idem-phones')
        self.brand = Brand.objects.create(name='Google', slug='conc-idem-google')
        self.product = Product.objects.create(
            name='Pixel 9 Pro',
            slug='conc-idem-pixel-9-pro',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='P9PRO-256-BLK',
            attributes={'storage': '256GB'},
            price=Decimal('99999.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant, on_hand_stock=5, reserved_stock=0)
        zone = DeliveryZone.objects.create(
            name='Concurrent Pune Zone',
            slug='conc-pune-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='411001', zone=zone, is_active=True)
        self.customer, _ = Customer.get_or_create_for_email('concurrent-idem@gmail.com')
        self.order_create_url = reverse('order-create')

    def tearDown(self):
        cache.clear()

    def test_concurrent_duplicate_submissions_produce_exactly_one_order_and_reservation(self):
        def _submit_same(index):
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=self.customer.user)
            res = client.post(
                self.order_create_url,
                {
                    'customer_name': 'Concurrent Buyer',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'home_delivery',
                    'payment_method': 'razorpay',
                    'building_details': 'Flat 10',
                    'street_locality': 'Main Street',
                    'area': 'Central',
                    'city': 'Pune',
                    'state': 'Maharashtra',
                    'pin_code': '411001',
                    'items': [
                        {
                            'product_id': self.product.id,
                            'variant_id': self.variant.id,
                            'quantity': 1,
                            'expected_unit_price': '99999.00',
                        }
                    ],
                    'expected_total': '99999.00',
                },
                format='json',
                HTTP_IDEMPOTENCY_KEY='chk-concurrent-001',
            )
            close_old_connections()
            return res.status_code, res.data.get('order_number')

        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(_submit_same, [1, 2, 3]))

        status_codes = sorted(code for code, _ in results)
        order_numbers = {num for _, num in results}

        self.assertEqual(status_codes, [200, 200, 201], f'Unexpected concurrent idempotency results: {results}')
        self.assertEqual(len(order_numbers), 1)
        self.assertEqual(Order.objects.count(), 1)

        inv = Inventory.objects.get(variant=self.variant)
        self.assertEqual(inv.reserved_stock, 1)
        self.assertEqual(inv.available_stock, 4)
        self.assertEqual(
            InventoryMovement.objects.filter(
                variant=self.variant,
                movement_type=InventoryMovement.MovementType.RESERVATION,
            ).count(),
            1,
        )
        self.assertEqual(OrderStatusHistory.objects.count(), 1)


_PHASE3_TEST_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\xf8\xff'
    b'\xff?\x00\x05\xfe\x02\xfe\r\xefF\xb8\x00\x00\x00\x00IEND\xaeB`\x82'
)

PHASE3_TEST_SETTINGS = {
    'EMAIL_DELIVERY_BACKEND': 'in_memory',
    'SHOP_OWNER_EMAIL': 'owner@isramobiles.test',
    'DELIVERY_CHARGE': Decimal('0.00'),
    'RAZORPAY_ENABLED': True,
    'RAZORPAY_KEY_ID': 'rzp_test_phase3_isra',
    'RAZORPAY_KEY_SECRET': 'test_key_secret_phase3_isra_only',
    'RAZORPAY_WEBHOOK_SECRET': 'test_webhook_secret_phase3_isra_only',
    'RAZORPAY_TEST_MODE_ONLY': True,
    'RAZORPAY_CURRENCY': 'INR',
    'UNPAID_ONLINE_ORDER_EXPIRY_MINUTES': 30,
    'UNPAID_UPI_QR_ORDER_EXPIRY_MINUTES': 60,
}


def _phase3_checkout_sig(gw_order_id, gw_payment_id):
    import hashlib
    import hmac

    msg = f'{gw_order_id}|{gw_payment_id}'.encode('utf-8')
    return hmac.new(
        PHASE3_TEST_SETTINGS['RAZORPAY_KEY_SECRET'].encode('utf-8'),
        msg,
        hashlib.sha256,
    ).hexdigest()


def _phase3_webhook_sig(raw_body):
    import hashlib
    import hmac

    return hmac.new(
        PHASE3_TEST_SETTINGS['RAZORPAY_WEBHOOK_SECRET'].encode('utf-8'),
        raw_body,
        hashlib.sha256,
    ).hexdigest()


@override_settings(**PHASE3_TEST_SETTINGS)
class UnpaidOrderLifecyclePhase3Tests(APITestCase):
    def setUp(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from payments.models import MerchantUPIQRConfig

        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._temp_media.name)
        self._media_override.enable()
        self.addCleanup(self._cleanup_media)

        UserModel = get_user_model()
        self.admin_user = UserModel.objects.create_user(
            username='phase3_admin',
            email='admin@isramobiles.test',
            password='admin-password-123',
            is_staff=True,
            is_superuser=True,
        )
        self.non_staff_user = UserModel.objects.create_user(
            username='phase3_nonstaff',
            email='regular@isramobiles.test',
            password='user-password-123',
            is_staff=False,
        )

        self.customer, _ = Customer.get_or_create_for_email('phase3buyer@gmail.com')
        self.other_customer, _ = Customer.get_or_create_for_email('phase3other@gmail.com')
        self.unverified_customer, _ = Customer.get_or_create_for_email('unverifiedphase3@gmail.com')
        Customer.objects.filter(pk=self.unverified_customer.pk).update(is_email_verified=False)
        self.unverified_customer.refresh_from_db()

        self.category = Category.objects.create(name='Smartphones', slug='p3-smartphones')
        self.brand = Brand.objects.create(name='Samsung', slug='p3-samsung')
        self.product = Product.objects.create(
            name='Galaxy S24 Ultra',
            slug='p3-galaxy-s24-ultra',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant_a = ProductVariant.objects.create(
            product=self.product,
            sku='S24U-256-BLK',
            attributes={'storage': '256GB', 'colour': 'Titanium Black'},
            price=Decimal('25000.00'),
            is_active=True,
        )
        self.variant_b = ProductVariant.objects.create(
            product=self.product,
            sku='S24U-CHARGER-45W',
            attributes={'type': '45W Adapter'},
            price=Decimal('3000.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=self.variant_a,
            on_hand_stock=10,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        Inventory.objects.create(
            variant=self.variant_b,
            on_hand_stock=10,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.qr_config = MerchantUPIQRConfig.objects.create(
            label='Phase 3 UPI Desk QR',
            merchant_name='ISRA MOBILES',
            upi_id='isramobiles@ybl',
            qr_image=SimpleUploadedFile('p3-qr.png', _PHASE3_TEST_PNG, content_type='image/png'),
            is_active=True,
            updated_by=self.admin_user,
        )
        self._order_seq = 0
        self.p3_zone = DeliveryZone.objects.create(
            name='Phase 3 BLR Zone',
            slug='p3-blr-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='560025', zone=self.p3_zone, is_active=True)
        self.order_create_url = reverse('order-create')
        self.payment_create_url = reverse('payment-create')
        self.payment_verify_url = reverse('payment-verify')
        self.webhook_url = reverse('payment-webhook-razorpay')
        self.upi_submit_url = reverse('payment-upi-qr-submit-utr')

    def _cleanup_media(self):
        self._media_override.disable()
        self._temp_media.cleanup()
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()

    def _create_order(
        self,
        *,
        customer=None,
        payment_method=Order.PaymentMethod.RAZORPAY,
        fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
        items=None,
        customer_email=None,
    ):
        self._order_seq += 1
        buyer = customer or self.customer
        self.client.force_authenticate(user=buyer.user)
        if items is None:
            items = [(self.variant_a, 1)]
        expected_total = sum((v.price * q for v, q in items), Decimal('0.00')).quantize(Decimal('0.01'))
        payload = {
            'customer_name': 'Phase Three Buyer',
            'customer_mobile': '9876543210',
            'fulfilment_method': fulfilment_method,
            'payment_method': payment_method,
            'items': [
                {
                    'product_id': v.product_id,
                    'variant_id': v.id,
                    'quantity': q,
                    'expected_unit_price': str(v.price),
                }
                for v, q in items
            ],
            'expected_total': str(expected_total),
        }
        if customer_email is not None:
            payload['customer_email'] = customer_email
        if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY:
            payload.update(
                {
                    'building_details': 'Flat 401',
                    'street_locality': 'Residency Road',
                    'area': 'Ashok Nagar',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pin_code': '560025',
                }
            )
        else:
            payload.update(
                {
                    'pickup_date': (timezone.localdate() + timedelta(days=2)).isoformat(),
                    'pickup_time': '12:00',
                }
            )
        res = self.client.post(
            self.order_create_url,
            payload,
            format='json',
            HTTP_IDEMPOTENCY_KEY=f'p3-create-{self._order_seq}',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return Order.objects.get(order_number=res.data['order_number']), res.data

    def _create_legacy_cod_order(
        self,
        *,
        customer=None,
        fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
        customer_email='',
    ):
        from inventory.services import reserve_stock_for_order

        buyer = customer or self.customer
        order = Order.objects.create(
            customer=buyer,
            customer_name='Legacy COD Buyer',
            customer_mobile='9876543210',
            customer_email=customer_email,
            fulfilment_method=fulfilment_method,
            payment_method=Order.PaymentMethod.PAY_ON_DELIVERY,
            building_details='Flat 401' if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY else '',
            street_locality='Residency Road' if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY else '',
            area='Ashok Nagar' if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY else '',
            city='Bengaluru' if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY else '',
            state='Karnataka' if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY else '',
            pin_code='560025' if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY else '',
            subtotal=self.variant_a.price,
            delivery_charge=Decimal('0.00'),
            total=self.variant_a.price,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=self.variant_a,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.variant_a.sku,
            variant_attributes=dict(self.variant_a.attributes or {}),
            unit_price=self.variant_a.price,
            quantity=1,
            line_subtotal=self.variant_a.price,
        )
        reserve_stock_for_order(order, {self.variant_a.id: 1})
        OrderStatusHistory.objects.create(
            order=order,
            previous_status='',
            new_status=Order.OrderStatus.PENDING,
            changed_by=None,
            note='Historical COD order fixture.',
            is_customer_visible=True,
        )
        order.refresh_from_db()
        return order, {'order_number': order.order_number}

    def _create_rzp_attempt(self, order, *, customer=None, gw_order_id='order_P3Default'):
        from payments.gateway import RazorpayGateway
        from payments.models import PaymentAttempt

        buyer = customer or self.customer
        self.client.force_authenticate(user=buyer.user)
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={
                'id': gw_order_id,
                'amount': int(order.total * 100),
                'currency': 'INR',
            },
        ):
            res = self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                format='json',
            )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return PaymentAttempt.objects.get(gateway_order_id=gw_order_id)

    def test_customer_cancel_unpaid_orders_across_eligible_methods_and_multi_variant_release(self):
        from notifications.models import Notification
        from payments.models import ManualUPIPayment, PaymentAttempt

        # 1. Multi-variant Razorpay pending order with CREATED attempt
        rzp_order, _ = self._create_order(
            payment_method=Order.PaymentMethod.RAZORPAY,
            items=[(self.variant_a, 2), (self.variant_b, 3)],
        )
        attempt = self._create_rzp_attempt(rzp_order, gw_order_id='order_CancelRzp1')

        InMemoryEmailOTPProvider.outbox.clear()
        self.client.force_authenticate(user=self.customer.user)
        cancel_url = reverse('my-orders-cancel', kwargs={'order_number': rzp_order.order_number})
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(cancel_url, {'reason': 'Ordered wrong storage size'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)

        rzp_order.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(rzp_order.order_status, Order.OrderStatus.CANCELLED)
        self.assertIsNotNone(rzp_order.cancelled_at)
        self.assertIsNone(rzp_order.expired_at)
        self.assertEqual(rzp_order.cancellation_reason, 'Cancelled by customer: Ordered wrong storage size')
        self.assertEqual(rzp_order.stock_state, Order.StockState.RELEASED)
        self.assertEqual(attempt.status, PaymentAttempt.Status.EXPIRED)
        self.assertEqual(res.data['order']['can_cancel'], False)
        self.assertEqual(res.data['order']['is_expired'], False)

        # Multi-variant inventory restored cleanly once without affecting on_hand_stock
        inv_a = Inventory.objects.get(variant=self.variant_a)
        inv_b = Inventory.objects.get(variant=self.variant_b)
        self.assertEqual((inv_a.on_hand_stock, inv_a.reserved_stock, inv_a.available_stock), (10, 0, 10))
        self.assertEqual((inv_b.on_hand_stock, inv_b.reserved_stock, inv_b.available_stock), (10, 0, 10))
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=rzp_order,
                movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
            ).count(),
            2,
        )
        self.assertTrue(
            OrderStatusHistory.objects.filter(
                order=rzp_order,
                new_status=Order.OrderStatus.CANCELLED,
                changed_by=self.customer.user,
                is_customer_visible=True,
                note='Cancelled by customer: Ordered wrong storage size',
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                customer=self.customer,
                order=rzp_order,
                notification_type=Notification.NotificationType.ORDER_CANCELLED,
            ).exists()
        )
        # Both customer email and owner alert sent on customer cancellation
        recipients = {m['to'] for m in InMemoryEmailOTPProvider.outbox}
        self.assertIn('phase3buyer@gmail.com', recipients)
        self.assertIn('owner@isramobiles.test', recipients)

        # Repeating cancellation on same order returns 409 and never double-releases
        res_again = self.client.post(cancel_url, {}, format='json')
        self.assertEqual(res_again.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res_again.data['code'], 'already_cancelled')
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=rzp_order,
                movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
            ).count(),
            2,
        )

        # 2. Eligible historical Pay on Delivery (PENDING & CONFIRMED), UPI_QR (unsubmitted & FAILED)
        pod_pending, _ = self._create_legacy_cod_order()
        pod_confirmed, _ = self._create_legacy_cod_order(
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
        )
        transition_order_status(
            pod_confirmed,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
            note='Confirmed desk pickup.',
        )
        upi_unsubmitted, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        upi_rejected, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        submit_res = self.client.post(
            self.upi_submit_url,
            {'order_number': upi_rejected.order_number, 'utr_number': 'UTRREJ12345678'},
            format='json',
        )
        self.assertEqual(submit_res.status_code, status.HTTP_201_CREATED, submit_res.data)
        from payments.services import reject_manual_upi_payment

        reject_manual_upi_payment(
            ManualUPIPayment.objects.get(order=upi_rejected),
            admin_user=self.admin_user,
            rejection_reason='Not credited yet',
        )

        for eligible_order in (pod_pending, pod_confirmed, upi_unsubmitted, upi_rejected):
            self.client.force_authenticate(user=self.customer.user)
            c_res = self.client.post(
                reverse('my-orders-cancel', kwargs={'order_number': eligible_order.order_number}),
                {},
                format='json',
            )
            self.assertEqual(c_res.status_code, status.HTTP_200_OK, c_res.data)
            eligible_order.refresh_from_db()
            self.assertEqual(eligible_order.order_status, Order.OrderStatus.CANCELLED)

        self.assertEqual(Inventory.objects.get(variant=self.variant_a).reserved_stock, 0)

    def test_customer_cancel_authorization_and_ineligible_state_rejections(self):
        from payments.gateway import RazorpayGateway

        order, _ = self._create_legacy_cod_order()
        cancel_url = reverse('my-orders-cancel', kwargs={'order_number': order.order_number})

        # Unauthenticated -> 401
        self.client.force_authenticate(user=None)
        unauth_res = self.client.post(cancel_url, {}, format='json')
        self.assertEqual(unauth_res.status_code, status.HTTP_401_UNAUTHORIZED)

        # Wrong customer -> 404 (prevents existence disclosure)
        self.client.force_authenticate(user=self.other_customer.user)
        other_res = self.client.post(cancel_url, {}, format='json')
        self.assertEqual(other_res.status_code, status.HTTP_404_NOT_FOUND)

        # Historical guest order (customer=None) -> 404 for authenticated user
        guest_order = Order.objects.create(
            customer=None,
            customer_name='Legacy Guest',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
            payment_method=Order.PaymentMethod.PAY_ON_DELIVERY,
            building_details='No 1',
            street_locality='Old Street',
            area='Old Area',
            city='Pune',
            state='Maharashtra',
            pin_code='411001',
            subtotal=Decimal('25000.00'),
            total=Decimal('25000.00'),
        )
        self.client.force_authenticate(user=self.customer.user)
        guest_res = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': guest_order.order_number}),
            {},
            format='json',
        )
        self.assertEqual(guest_res.status_code, status.HTTP_404_NOT_FOUND)

        # UPI QR PENDING_VERIFICATION -> 409 verification_in_progress
        upi_verifying, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            self.upi_submit_url,
            {'order_number': upi_verifying.order_number, 'utr_number': 'UTRVERIFY112233'},
            format='json',
        )
        ver_res = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': upi_verifying.order_number}),
            {},
            format='json',
        )
        self.assertEqual(ver_res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(ver_res.data['code'], 'payment_verification_pending')

        # Razorpay AUTHORIZED -> 409 payment_authorization_pending
        auth_order, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        self._create_rzp_attempt(auth_order, gw_order_id='order_AuthHold1')
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_AuthHold1',
                'order_id': 'order_AuthHold1',
                'amount': int(auth_order.total * 100),
                'currency': 'INR',
                'status': 'authorized',
            },
        ):
            v_auth = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': auth_order.order_number,
                    'razorpay_order_id': 'order_AuthHold1',
                    'razorpay_payment_id': 'pay_AuthHold1',
                    'razorpay_signature': _phase3_checkout_sig('order_AuthHold1', 'pay_AuthHold1'),
                },
                format='json',
            )
        self.assertEqual(v_auth.status_code, status.HTTP_200_OK)
        self.assertFalse(v_auth.data['captured'])
        auth_cancel = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': auth_order.order_number}),
            {},
            format='json',
        )
        self.assertEqual(auth_cancel.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(auth_cancel.data['code'], 'payment_authorization_pending')

        # Paid online order -> 409 already_paid
        paid_order, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        self._create_rzp_attempt(paid_order, gw_order_id='order_PaidBlock1')
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_PaidBlock1',
                'order_id': 'order_PaidBlock1',
                'amount': int(paid_order.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            self.client.post(
                self.payment_verify_url,
                {
                    'order_number': paid_order.order_number,
                    'razorpay_order_id': 'order_PaidBlock1',
                    'razorpay_payment_id': 'pay_PaidBlock1',
                    'razorpay_signature': _phase3_checkout_sig('order_PaidBlock1', 'pay_PaidBlock1'),
                },
                format='json',
            )
        paid_cancel = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': paid_order.order_number}),
            {},
            format='json',
        )
        self.assertEqual(paid_cancel.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(paid_cancel.data['code'], 'already_paid')

        # Fulfilment stages (PROCESSING, SHIPPED, DELIVERED, PICKED_UP) -> 409 order_not_cancellable
        transition_order_status(order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)
        transition_order_status(order, Order.OrderStatus.PROCESSING, changed_by=self.admin_user)
        proc_cancel = self.client.post(cancel_url, {}, format='json')
        self.assertEqual(proc_cancel.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(proc_cancel.data['code'], 'order_not_cancellable')

        transition_order_status(order, Order.OrderStatus.SHIPPED, changed_by=self.admin_user)
        self.assertEqual(self.client.post(cancel_url, {}, format='json').status_code, status.HTTP_409_CONFLICT)
        transition_order_status(order, Order.OrderStatus.DELIVERED, changed_by=self.admin_user)
        self.assertEqual(self.client.post(cancel_url, {}, format='json').status_code, status.HTTP_409_CONFLICT)

        pickup_order, _ = self._create_legacy_cod_order(
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
        )
        transition_order_status(pickup_order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)
        transition_order_status(pickup_order, Order.OrderStatus.PROCESSING, changed_by=self.admin_user)
        transition_order_status(pickup_order, Order.OrderStatus.READY_FOR_PICKUP, changed_by=self.admin_user)
        self.assertEqual(
            self.client.post(
                reverse('my-orders-cancel', kwargs={'order_number': pickup_order.order_number}),
                {},
                format='json',
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        transition_order_status(pickup_order, Order.OrderStatus.PICKED_UP, changed_by=self.admin_user)
        picked_cancel = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': pickup_order.order_number}),
            {},
            format='json',
        )
        self.assertEqual(picked_cancel.status_code, status.HTTP_409_CONFLICT)

    def test_expire_unpaid_orders_command_dry_run_scopes_skips_and_idempotency(self):
        import io
        from django.core.management import call_command
        from payments.gateway import RazorpayGateway
        from payments.models import ManualUPIPayment
        from payments.services import reject_manual_upi_payment

        past_deadline = timezone.now() - timedelta(minutes=10)
        future_deadline = timezone.now() + timedelta(minutes=25)

        # 1. Overdue Razorpay (should expire)
        exp_rzp, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        self._create_rzp_attempt(exp_rzp, gw_order_id='order_ExpRzp1')
        Order.objects.filter(pk=exp_rzp.pk).update(payment_expires_at=past_deadline)

        # 2. Future Razorpay (not yet due)
        fut_rzp, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        Order.objects.filter(pk=fut_rzp.pk).update(payment_expires_at=future_deadline)

        # 3. Overdue Razorpay with AUTHORIZED attempt (must be skipped!)
        auth_rzp, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        self._create_rzp_attempt(auth_rzp, gw_order_id='order_ExpAuth1')
        self.client.force_authenticate(user=self.customer.user)
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_ExpAuth1',
                'order_id': 'order_ExpAuth1',
                'amount': int(auth_rzp.total * 100),
                'currency': 'INR',
                'status': 'authorized',
            },
        ):
            self.client.post(
                self.payment_verify_url,
                {
                    'order_number': auth_rzp.order_number,
                    'razorpay_order_id': 'order_ExpAuth1',
                    'razorpay_payment_id': 'pay_ExpAuth1',
                    'razorpay_signature': _phase3_checkout_sig('order_ExpAuth1', 'pay_ExpAuth1'),
                },
                format='json',
            )
        Order.objects.filter(pk=auth_rzp.pk).update(payment_expires_at=past_deadline)

        # 4. Overdue unsubmitted UPI QR (should expire)
        exp_upi_empty, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        Order.objects.filter(pk=exp_upi_empty.pk).update(payment_expires_at=past_deadline)

        # 5. Overdue rejected UPI QR (FAILED -> should expire)
        exp_upi_rej, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            self.upi_submit_url,
            {'order_number': exp_upi_rej.order_number, 'utr_number': 'UTREXPFAILED111'},
            format='json',
        )
        reject_manual_upi_payment(
            ManualUPIPayment.objects.get(order=exp_upi_rej),
            admin_user=self.admin_user,
            rejection_reason='Rejected prior to expiry',
        )
        Order.objects.filter(pk=exp_upi_rej.pk).update(payment_expires_at=past_deadline)

        # 6. Overdue UPI QR in PENDING_VERIFICATION (must NOT expire!)
        ver_upi, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            self.upi_submit_url,
            {'order_number': ver_upi.order_number, 'utr_number': 'UTREXPPENDING222'},
            format='json',
        )
        Order.objects.filter(pk=ver_upi.pk).update(payment_expires_at=past_deadline)

        # 7. Historical Pay on Delivery even with forced past timestamp MUST NEVER expire
        pod_order, _ = self._create_legacy_cod_order()
        Order.objects.filter(pk=pod_order.pk).update(payment_expires_at=past_deadline)

        InMemoryEmailOTPProvider.outbox.clear()

        # Dry run inspects without mutation (SQL query already excludes AUTHORIZED and PENDING_VERIFICATION)
        from payments.services import evaluate_unpaid_order_expiry, expire_unpaid_order_with_outcome

        dry_out = io.StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command('expire_unpaid_orders', dry_run=True, limit=100, stdout=dry_out)
        self.assertIn('[DRY RUN] Checked 3 candidate(s): 3 would expire, 0 skipped, 0 failed.', dry_out.getvalue())
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)
        self.assertEqual(evaluate_unpaid_order_expiry(auth_rzp.id)[0], 'skipped')
        self.assertEqual(evaluate_unpaid_order_expiry(ver_upi.id)[0], 'skipped')
        self.assertEqual(expire_unpaid_order_with_outcome(auth_rzp.id, require_past_deadline=True), 'skipped')
        for o in (exp_rzp, exp_upi_empty, exp_upi_rej):
            o.refresh_from_db()
            self.assertEqual(o.order_status, Order.OrderStatus.PENDING)

        # Real execution expires the 3 eligible unpaid orders and leaves AUTHORIZED untouched
        run_out = io.StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command('expire_unpaid_orders', limit=100, stdout=run_out)
        self.assertIn('Expired and released stock for 3 unpaid online order(s)', run_out.getvalue())

        for o in (exp_rzp, exp_upi_empty, exp_upi_rej):
            o.refresh_from_db()
            self.assertEqual(o.order_status, Order.OrderStatus.CANCELLED)
            self.assertIsNotNone(o.expired_at)
            self.assertEqual(o.stock_state, Order.StockState.RELEASED)

        for kept in (fut_rzp, auth_rzp, ver_upi, pod_order):
            kept.refresh_from_db()
            self.assertEqual(kept.order_status, Order.OrderStatus.PENDING)
            self.assertEqual(kept.stock_state, Order.StockState.RESERVED)

        # Only the 3 expired orders send customer-only expiry emails (PoD never receives one)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 3)
        self.assertTrue(all(m['to'] == 'phase3buyer@gmail.com' for m in InMemoryEmailOTPProvider.outbox))
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).reserved_stock, 4)

        # Re-running command is strictly idempotent
        InMemoryEmailOTPProvider.outbox.clear()
        second_out = io.StringIO()
        call_command('expire_unpaid_orders', limit=100, stdout=second_out)
        self.assertIn('Expired and released stock for 0 unpaid online order(s)', second_out.getvalue())
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).reserved_stock, 4)

    def test_late_payment_protection_verify_webhook_upi_and_deadline_expiry_lock(self):
        import json
        from notifications.models import Notification
        from payments.gateway import RazorpayGateway
        from payments.models import (
            ManualUPIPayment,
            ManualUPIPaymentAuditLog,
            PaymentAttempt,
            PaymentAttemptAuditLog,
        )
        from payments.services import PaymentExpiredError, approve_manual_upi_payment

        # Case A: Customer cancels unpaid Razorpay order BEFORE verify endpoint receives 'captured'
        order_a, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        attempt_a = self._create_rzp_attempt(order_a, gw_order_id='order_LateVerifyA')
        self.client.force_authenticate(user=self.customer.user)
        c_res = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': order_a.order_number}),
            {},
            format='json',
        )
        self.assertEqual(c_res.status_code, status.HTTP_200_OK)
        InMemoryEmailOTPProvider.outbox.clear()

        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_LateVerifyA',
                'order_id': 'order_LateVerifyA',
                'amount': int(order_a.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            with self.captureOnCommitCallbacks(execute=True):
                late_v = self.client.post(
                    self.payment_verify_url,
                    {
                        'order_number': order_a.order_number,
                        'razorpay_order_id': 'order_LateVerifyA',
                        'razorpay_payment_id': 'pay_LateVerifyA',
                        'razorpay_signature': _phase3_checkout_sig('order_LateVerifyA', 'pay_LateVerifyA'),
                    },
                    format='json',
                )
        self.assertEqual(late_v.status_code, status.HTTP_410_GONE)

        # Verify NEEDS_RECOVERY persisted cleanly despite 410 response (atomic rollback bug fixed!)
        order_a.refresh_from_db()
        attempt_a.refresh_from_db()
        self.assertEqual(order_a.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(order_a.stock_state, Order.StockState.RELEASED)
        self.assertEqual(attempt_a.status, PaymentAttempt.Status.NEEDS_RECOVERY)
        self.assertEqual(attempt_a.gateway_payment_id, 'pay_LateVerifyA')
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).reserved_stock, 0)
        self.assertTrue(
            PaymentAttemptAuditLog.objects.filter(
                payment_attempt=attempt_a,
                action=PaymentAttemptAuditLog.Action.RECOVERY_FLAGGED,
            ).exists()
        )
        rec_notif = Notification.objects.get(
            customer=self.customer,
            order=order_a,
            notification_type=Notification.NotificationType.PAYMENT_RECONCILIATION_REQUIRED,
        )
        self.assertNotIn('pay_LateVerifyA', rec_notif.message)

        customer_emails = [m for m in InMemoryEmailOTPProvider.outbox if m['to'] == 'phase3buyer@gmail.com']
        owner_emails = [m for m in InMemoryEmailOTPProvider.outbox if m['to'] == 'owner@isramobiles.test']
        self.assertEqual(len(customer_emails), 1)
        self.assertEqual(len(owner_emails), 1)
        self.assertNotIn('pay_LateVerifyA', customer_emails[0]['text'])
        self.assertNotIn('pay_LateVerifyA', customer_emails[0]['html'])
        self.assertIn('URGENT', owner_emails[0]['subject'])

        # Case B: Overdue Razorpay order NOT YET swept by cron receives webhook payment.captured
        order_b, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        attempt_b = self._create_rzp_attempt(order_b, gw_order_id='order_LateWhB')
        Order.objects.filter(pk=order_b.pk).update(
            payment_expires_at=timezone.now() - timedelta(minutes=5)
        )
        InMemoryEmailOTPProvider.outbox.clear()

        wh_payload = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_LateWhB',
                        'order_id': 'order_LateWhB',
                        'amount': int(order_b.total * 100),
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        wh_sig = _phase3_webhook_sig(wh_payload)

        self.client.force_authenticate(user=None)
        with self.captureOnCommitCallbacks(execute=True):
            wh_res = self.client.post(
                self.webhook_url,
                data=wh_payload,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=wh_sig,
                HTTP_X_RAZORPAY_EVENT_ID='evt_late_wh_b_1',
            )
        self.assertEqual(wh_res.status_code, status.HTTP_200_OK)

        order_b.refresh_from_db()
        attempt_b.refresh_from_db()
        self.assertEqual(order_b.order_status, Order.OrderStatus.CANCELLED)
        self.assertIsNotNone(order_b.expired_at)
        self.assertEqual(order_b.stock_state, Order.StockState.RELEASED)
        self.assertEqual(attempt_b.status, PaymentAttempt.Status.NEEDS_RECOVERY)
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=order_b,
                movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
            ).count(),
            1,
        )
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).reserved_stock, 0)
        # 3 emails: customer expiry notice, customer reconciliation notice, owner alert
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 3)
        self.assertEqual(
            len([m for m in InMemoryEmailOTPProvider.outbox if m['to'] == 'owner@isramobiles.test']),
            1,
        )
        self.assertEqual(
            len([m for m in InMemoryEmailOTPProvider.outbox if m['to'] == 'phase3buyer@gmail.com']),
            2,
        )

        # Duplicate webhook event for same payment ID must NOT duplicate logs or emails
        InMemoryEmailOTPProvider.outbox.clear()
        wh_dup = self.client.post(
            self.webhook_url,
            data=wh_payload,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=wh_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_late_wh_b_2',
        )
        self.assertEqual(wh_dup.status_code, status.HTTP_200_OK)
        self.assertEqual(
            PaymentAttemptAuditLog.objects.filter(
                payment_attempt=attempt_b,
                action=PaymentAttemptAuditLog.Action.RECOVERY_FLAGGED,
            ).count(),
            1,
        )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

        # Case C: Cancelled UPI order cannot be activated by expired submission OR late UTR submission
        from payments.services import PaymentStateError

        order_c, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            self.upi_submit_url,
            {'order_number': order_c.order_number, 'utr_number': 'UTRLATEAPPROVE333'},
            format='json',
        )
        upi_sub = ManualUPIPayment.objects.get(order=order_c)
        transition_order_status(
            order_c,
            Order.OrderStatus.CANCELLED,
            changed_by=None,
            is_customer_visible=True,
            note='Simulated expiry race before admin approve.',
            is_auto_expired=True,
        )
        upi_sub.refresh_from_db()
        self.assertEqual(upi_sub.status, ManualUPIPayment.Status.EXPIRED)
        with self.assertRaises(PaymentStateError):
            approve_manual_upi_payment(upi_sub, admin_user=self.admin_user, review_note='Bank settled late')

        # Late UTR submission against cancelled UPI order flags NEEDS_RECOVERY without reactivating order/stock
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            late_utr_res = self.client.post(
                self.upi_submit_url,
                {'order_number': order_c.order_number, 'utr_number': 'UTRLATEAPPROVE444'},
                format='json',
            )
        self.assertEqual(late_utr_res.status_code, status.HTTP_410_GONE)
        late_upi = ManualUPIPayment.objects.get(order=order_c, utr_number='UTRLATEAPPROVE444')
        order_c.refresh_from_db()
        self.assertEqual(order_c.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(order_c.stock_state, Order.StockState.RELEASED)
        self.assertEqual(late_upi.status, ManualUPIPayment.Status.NEEDS_RECOVERY)
        self.assertTrue(
            ManualUPIPaymentAuditLog.objects.filter(
                manual_payment=late_upi,
                action=ManualUPIPaymentAuditLog.Action.RECOVERY_FLAGGED,
            ).exists()
        )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)

        # Overdue UPI order with active PENDING_VERIFICATION approved after deadline also flags NEEDS_RECOVERY safely
        order_d, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            self.upi_submit_url,
            {'order_number': order_d.order_number, 'utr_number': 'UTRLATEAPPROVE555'},
            format='json',
        )
        upi_sub_d = ManualUPIPayment.objects.get(order=order_d)
        Order.objects.filter(pk=order_d.pk).update(payment_expires_at=timezone.now() - timedelta(minutes=5))
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(PaymentExpiredError):
                approve_manual_upi_payment(upi_sub_d, admin_user=self.admin_user, review_note='Bank settled after window')

        order_d.refresh_from_db()
        upi_sub_d.refresh_from_db()
        self.assertEqual(order_d.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(order_d.stock_state, Order.StockState.RELEASED)
        self.assertEqual(upi_sub_d.status, ManualUPIPayment.Status.NEEDS_RECOVERY)
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).reserved_stock, 0)

    def test_admin_filters_unified_reconciliation_resolution_and_unverified_email_guard(self):
        import json
        from django.forms.models import model_to_dict
        from payments.admin import PaymentAttemptAdmin
        from payments.gateway import RazorpayGateway
        from payments.models import PaymentAttempt, PaymentAttemptAuditLog
        from .admin import (
            LatePaymentReconciliationFilter,
            PendingUPIVerificationFilter,
            UnpaidExpiryFilter,
        )

        # Setup one order needing late Razorpay reconciliation
        rec_order, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        rec_attempt = self._create_rzp_attempt(rec_order, gw_order_id='order_AdminRec1')
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': rec_order.order_number}),
            {},
            format='json',
        )
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_AdminRec1',
                'order_id': 'order_AdminRec1',
                'amount': int(rec_order.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            self.client.post(
                self.payment_verify_url,
                {
                    'order_number': rec_order.order_number,
                    'razorpay_order_id': 'order_AdminRec1',
                    'razorpay_payment_id': 'pay_AdminRec1',
                    'razorpay_signature': _phase3_checkout_sig('order_AdminRec1', 'pay_AdminRec1'),
                },
                format='json',
            )

        # Verify custom filters on OrderAdmin
        rf = RequestFactory()
        order_admin = OrderAdmin(Order, AdminSite())
        req_rec = rf.get('/admin/orders/order/?reconciliation=needs_recovery')
        rec_filter = LatePaymentReconciliationFilter(
            req_rec, dict(req_rec.GET), Order, order_admin
        )
        self.assertEqual(list(rec_filter.queryset(req_rec, Order.objects.all())), [rec_order])

        upi_order, _ = self._create_order(payment_method=Order.PaymentMethod.UPI_QR)
        self.client.force_authenticate(user=self.customer.user)
        self.client.post(
            self.upi_submit_url,
            {'order_number': upi_order.order_number, 'utr_number': 'UTRADMFILTER555'},
            format='json',
        )
        req_upi = rf.get('/admin/orders/order/?upi_queue=pending_verification')
        upi_filter = PendingUPIVerificationFilter(
            req_upi, dict(req_upi.GET), Order, order_admin
        )
        self.assertEqual(list(upi_filter.queryset(req_upi, Order.objects.all())), [upi_order])

        rzp_overdue, _ = self._create_order(payment_method=Order.PaymentMethod.RAZORPAY)
        Order.objects.filter(pk=rzp_overdue.pk).update(
            payment_expires_at=timezone.now() - timedelta(minutes=2)
        )
        req_exp = rf.get('/admin/orders/order/?unpaid_expiry=overdue_pending')
        exp_filter = UnpaidExpiryFilter(req_exp, dict(req_exp.GET), Order, order_admin)
        self.assertEqual(list(exp_filter.queryset(req_exp, Order.objects.all())), [rzp_overdue])

        # PaymentAttemptAdmin remains strictly read-only
        req_staff = rf.get('/admin/payments/paymentattempt/')
        req_staff.user = self.admin_user
        self.assertFalse(PaymentAttemptAdmin(PaymentAttempt, AdminSite()).has_change_permission(req_staff))

        # OrderAdminForm requires reconciliation_note when resolving reconciliation
        rec_order.refresh_from_db()
        base_form_data = {
            k: ('' if v is None else v)
            for k, v in model_to_dict(rec_order, fields=OrderAdminForm.Meta.fields).items()
        }
        missing_note_form = OrderAdminForm(
            data={**base_form_data, 'reconciliation_decision': 'refunded', 'reconciliation_note': ''},
            instance=rec_order,
        )
        self.assertFalse(missing_note_form.is_valid())
        self.assertIn('reconciliation_note', missing_note_form.errors)

        missing_refund_form = OrderAdminForm(
            data={**base_form_data, 'reconciliation_decision': 'refunded', 'reconciliation_note': 'Refund issued'},
            instance=rec_order,
        )
        self.assertFalse(missing_refund_form.is_valid())

        refund_ts = timezone.now() - timedelta(minutes=1)
        valid_form = OrderAdminForm(
            data={
                **base_form_data,
                'reconciliation_decision': 'refunded',
                'reconciliation_note': 'Razorpay full refund issued via dashboard.',
                'refund_reference': 'rfnd_TestAdmin123',
                'refund_amount': '25000.00',
                'refund_confirmed_at': refund_ts.strftime('%Y-%m-%d %H:%M:%S'),
            },
            instance=rec_order,
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)
        req_post = rf.post('/admin/orders/order/')
        req_post.user = self.admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        setattr(req_post, 'session', 'session')
        req_post._messages = FallbackStorage(req_post)
        saved = valid_form.save(commit=False)
        order_admin.save_model(req_post, saved, valid_form, change=True)

        rec_attempt.refresh_from_db()
        rec_order.refresh_from_db()
        self.assertEqual(rec_attempt.status, PaymentAttempt.Status.RECOVERY_RESOLVED)
        self.assertEqual(rec_attempt.recovery_resolved_by, self.admin_user)
        self.assertEqual(rec_attempt.refund_reference, 'rfnd_TestAdmin123')
        self.assertEqual(rec_attempt.refund_amount, Decimal('25000.00'))
        self.assertIsNotNone(rec_attempt.refund_confirmed_at)
        self.assertIn('rfnd_TestAdmin123', rec_attempt.recovery_note)
        self.assertEqual(rec_order.order_status, Order.OrderStatus.CANCELLED)
        self.assertTrue(
            PaymentAttemptAuditLog.objects.filter(
                payment_attempt=rec_attempt,
                action=PaymentAttemptAuditLog.Action.RECOVERY_RESOLVED,
            ).exists()
        )

        # Duplicate webhook after resolution must NOT revert RECOVERY_RESOLVED back to NEEDS_RECOVERY
        dup_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_AdminRec1',
                        'order_id': 'order_AdminRec1',
                        'amount': int(rec_order.total * 100),
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        self.client.force_authenticate(user=None)
        self.client.post(
            self.webhook_url,
            data=dup_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=_phase3_webhook_sig(dup_body),
            HTTP_X_RAZORPAY_EVENT_ID='evt_after_resolve_1',
        )
        rec_attempt.refresh_from_db()
        self.assertEqual(rec_attempt.status, PaymentAttempt.Status.RECOVERY_RESOLVED)

        # Unverified customer account MUST NOT receive customer emails (even if order.customer_email was populated)
        unver_order, _ = self._create_legacy_cod_order(
            customer=self.unverified_customer,
            customer_email='unverifiedphase3@gmail.com',
        )
        InMemoryEmailOTPProvider.outbox.clear()
        self.client.force_authenticate(user=self.unverified_customer.user)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse('my-orders-cancel', kwargs={'order_number': unver_order.order_number}),
                {},
                format='json',
            )
        sent_to = {m['to'] for m in InMemoryEmailOTPProvider.outbox}
        self.assertNotIn('unverifiedphase3@gmail.com', sent_to)
        self.assertIn('owner@isramobiles.test', sent_to)


@override_settings(**PHASE3_TEST_SETTINGS)
class UnpaidOrderConcurrencyPostgreSQLTests(APITransactionTestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='p3-conc-phones')
        self.brand = Brand.objects.create(name='Apple', slug='p3-conc-apple')
        self.product = Product.objects.create(
            name='iPhone 16 Pro',
            slug='p3-conc-iphone-16-pro',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant_a = ProductVariant.objects.create(
            product=self.product,
            sku='IP16P-256-TIT',
            attributes={'storage': '256GB'},
            price=Decimal('119900.00'),
            is_active=True,
        )
        self.variant_b = ProductVariant.objects.create(
            product=self.product,
            sku='IP16P-CASE-CLR',
            attributes={'type': 'Clear Case'},
            price=Decimal('4900.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant_a, on_hand_stock=10, reserved_stock=0)
        Inventory.objects.create(variant=self.variant_b, on_hand_stock=10, reserved_stock=0)
        conc_zone = DeliveryZone.objects.create(
            name='P3 Conc Zone',
            slug='p3-conc-blr-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='560001', zone=conc_zone, is_active=True)
        self.customer, _ = Customer.get_or_create_for_email('p3-conc-buyer@gmail.com')
        self.order_create_url = reverse('order-create')
        self.payment_create_url = reverse('payment-create')
        self.webhook_url = reverse('payment-webhook-razorpay')

    def tearDown(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()

    def _create_rzp_order_and_attempt(self, *, gw_order_id, idem_key):
        from payments.gateway import RazorpayGateway

        client = APIClient()
        client.force_authenticate(user=self.customer.user)
        order_res = client.post(
            self.order_create_url,
            {
                'customer_name': 'Concurrent Phase Three',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'home_delivery',
                'payment_method': 'razorpay',
                'building_details': 'No 22',
                'street_locality': 'Church Street',
                'area': 'Central',
                'city': 'Bengaluru',
                'state': 'Karnataka',
                'pin_code': '560001',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant_a.id,
                        'quantity': 2,
                        'expected_unit_price': '119900.00',
                    },
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant_b.id,
                        'quantity': 1,
                        'expected_unit_price': '4900.00',
                    },
                ],
                'expected_total': '244700.00',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=idem_key,
        )
        self.assertEqual(order_res.status_code, status.HTTP_201_CREATED, order_res.data)
        order = Order.objects.get(order_number=order_res.data['order_number'])
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={
                'id': gw_order_id,
                'amount': int(order.total * 100),
                'currency': 'INR',
            },
        ):
            pay_res = client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                format='json',
            )
        self.assertEqual(pay_res.status_code, status.HTTP_201_CREATED, pay_res.data)
        return order

    def test_concurrent_expiry_workers_release_multi_variant_stock_strictly_once(self):
        import threading
        from payments.services import expire_unpaid_order_with_outcome

        order = self._create_rzp_order_and_attempt(
            gw_order_id='order_ConcExp1',
            idem_key='conc-exp-multi-1',
        )
        Order.objects.filter(pk=order.pk).update(
            payment_expires_at=timezone.now() - timedelta(minutes=15)
        )

        barrier = threading.Barrier(2)

        def _worker(_idx):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return expire_unpaid_order_with_outcome(
                    order.id,
                    skip_locked=True,
                    require_past_deadline=True,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_worker, range(2)))

        self.assertEqual(sorted(outcomes), ['expired', 'skipped'])

        inv_a = Inventory.objects.get(variant=self.variant_a)
        inv_b = Inventory.objects.get(variant=self.variant_b)
        self.assertEqual((inv_a.on_hand_stock, inv_a.reserved_stock, inv_a.available_stock), (10, 0, 10))
        self.assertEqual((inv_b.on_hand_stock, inv_b.reserved_stock, inv_b.available_stock), (10, 0, 10))
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=order,
                movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
            ).count(),
            2,
        )
        self.assertEqual(
            OrderStatusHistory.objects.filter(
                order=order,
                new_status=Order.OrderStatus.CANCELLED,
            ).count(),
            1,
        )

    def test_concurrent_cancel_and_razorpay_webhook_capture_leave_consistent_terminal_state(self):
        import json
        import threading
        from payments.models import PaymentAttempt

        order = self._create_rzp_order_and_attempt(
            gw_order_id='order_ConcRace1',
            idem_key='conc-cancel-vs-wh-1',
        )
        cancel_url = reverse('my-orders-cancel', kwargs={'order_number': order.order_number})
        wh_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_ConcRace1',
                        'order_id': 'order_ConcRace1',
                        'amount': int(order.total * 100),
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        wh_sig = _phase3_webhook_sig(wh_body)

        barrier = threading.Barrier(2)

        def _cancel_worker():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=self.customer.user)
                barrier.wait(timeout=5)
                return client.post(cancel_url, {'reason': 'Concurrent cancel'}, format='json').status_code
            finally:
                connections.close_all()

        def _webhook_worker():
            close_old_connections()
            try:
                client = APIClient()
                barrier.wait(timeout=5)
                return client.post(
                    self.webhook_url,
                    data=wh_body,
                    content_type='application/json',
                    HTTP_X_RAZORPAY_SIGNATURE=wh_sig,
                    HTTP_X_RAZORPAY_EVENT_ID='evt_conc_race_1',
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            cancel_fut = pool.submit(_cancel_worker)
            wh_fut = pool.submit(_webhook_worker)
            cancel_status = cancel_fut.result(timeout=15)
            wh_status = wh_fut.result(timeout=15)

        self.assertEqual(wh_status, status.HTTP_200_OK)
        self.assertIn(cancel_status, (status.HTTP_200_OK, status.HTTP_409_CONFLICT))

        order.refresh_from_db()
        attempt = PaymentAttempt.objects.get(gateway_order_id='order_ConcRace1')
        inv_a = Inventory.objects.get(variant=self.variant_a)
        inv_b = Inventory.objects.get(variant=self.variant_b)

        if cancel_status == status.HTTP_200_OK:
            # Cancel won first; webhook arrived after cancellation and triggered late-payment recovery
            self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)
            self.assertEqual(order.stock_state, Order.StockState.RELEASED)
            self.assertEqual(attempt.status, PaymentAttempt.Status.NEEDS_RECOVERY)
            self.assertEqual(inv_a.reserved_stock, 0)
            self.assertEqual(inv_b.reserved_stock, 0)
        else:
            # Webhook capture won first; cancel cleanly returned 409 and stock stays reserved
            self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
            self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
            self.assertEqual(order.stock_state, Order.StockState.RESERVED)
            self.assertEqual(attempt.status, PaymentAttempt.Status.CAPTURED)
            self.assertEqual(inv_a.reserved_stock, 2)
            self.assertEqual(inv_b.reserved_stock, 1)


@override_settings(
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test',
    RAZORPAY_ENABLED=True,
    RAZORPAY_KEY_ID='rzp_test_zone_online',
    RAZORPAY_KEY_SECRET='rzp_sec_zone_online',
)
class OnlineOnlyAndDeliveryZoneTests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='z-phones')
        self.brand = Brand.objects.create(name='Apple', slug='z-apple')
        self.product = Product.objects.create(
            name='iPhone 16',
            slug='z-iphone-16',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='Z-IP16-128',
            attributes={'storage': '128GB'},
            price=Decimal('69999.00'),
            is_active=True,
        )
        self.cheap_variant = ProductVariant.objects.create(
            product=self.product,
            sku='Z-IP16-CASE',
            attributes={'type': 'MagSafe Case'},
            price=Decimal('1999.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant, on_hand_stock=10, reserved_stock=0, is_configured=True)
        Inventory.objects.create(variant=self.cheap_variant, on_hand_stock=10, reserved_stock=0, is_configured=True)
        self.customer, _ = Customer.get_or_create_for_email('zonebuyer@gmail.com')
        self.order_create_url = reverse('order-create')
        self.quote_url = reverse('orders-delivery-quote')
        self.config_url = reverse('orders-config')

    def tearDown(self):
        cache.clear()

    def _delivery_payload(self, *, variant=None, pin_code='560001', payment_method='razorpay', **extra):
        v = variant or self.cheap_variant
        payload = {
            'customer_name': 'Zone Customer',
            'customer_mobile': '9876543210',
            'customer_email': 'zonebuyer@gmail.com',
            'fulfilment_method': 'home_delivery',
            'payment_method': payment_method,
            'building_details': 'Flat 3B',
            'street_locality': 'MG Road',
            'area': 'Central',
            'city': 'Bengaluru',
            'state': 'Karnataka',
            'pin_code': pin_code,
            'items': [{'product_id': self.product.id, 'variant_id': v.id, 'quantity': 1}],
        }
        payload.update(extra)
        return payload

    def test_online_only_enforcement_blocks_cod_while_preserving_historical_cod_orders(self):
        self.client.force_authenticate(user=self.customer.user)

        cfg = self.client.get(self.config_url)
        self.assertEqual(cfg.status_code, status.HTTP_200_OK)
        self.assertTrue(cfg.data['online_only_payments'])
        self.assertIn('razorpay', cfg.data['allowed_payment_methods'])
        self.assertNotIn('pay_on_delivery', cfg.data['allowed_payment_methods'])
        self.assertEqual(cfg.data['delivery_pricing_mode'], 'pin_zone')

        # 1. Both store_pickup and home_delivery reject pay_on_delivery & omitted payment_method
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        cod_pickup = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'COD Reject',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'pay_on_delivery',
                'pickup_date': tomorrow,
                'pickup_time': '12:00',
                'items': [{'product_id': self.product.id, 'variant_id': self.cheap_variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(cod_pickup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('payment_method', cod_pickup.data)
        self.assertIn('no longer available', str(cod_pickup.data['payment_method']).lower())

        omitted_method = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Missing Method',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'pickup_date': tomorrow,
                'pickup_time': '12:00',
                'items': [{'product_id': self.product.id, 'variant_id': self.cheap_variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(omitted_method.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('payment_method', omitted_method.data)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Inventory.objects.get(variant=self.cheap_variant).reserved_stock, 0)

        # 2. Store pickup still works cleanly with online payment at Rs 0.00 delivery
        pickup_ok = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Online Pickup',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': tomorrow,
                'pickup_time': '15:00',
                'items': [{'product_id': self.product.id, 'variant_id': self.cheap_variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(pickup_ok.status_code, status.HTTP_201_CREATED)
        self.assertEqual(pickup_ok.data['delivery_charge'], '0.00')
        self.assertEqual(pickup_ok.data['delivery_zone_name'], 'Store Pickup')
        self.assertEqual(pickup_ok.data['total'], '1999.00')

        # 3. Historical COD order already in PostgreSQL stays readable in My Orders
        legacy_cod = Order.objects.create(
            customer=self.customer,
            customer_name='Historical COD Customer',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
            payment_method=Order.PaymentMethod.PAY_ON_DELIVERY,
            building_details='Old Address 1',
            street_locality='Road 1',
            area='Old Area',
            city='Pune',
            state='Maharashtra',
            pin_code='411001',
            subtotal=Decimal('1999.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('1999.00'),
        )
        OrderItem.objects.create(
            order=legacy_cod,
            product=self.product,
            variant=self.cheap_variant,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.cheap_variant.sku,
            unit_price=self.cheap_variant.price,
            quantity=1,
            line_subtotal=self.cheap_variant.price,
        )
        list_res = self.client.get(reverse('my-orders-list'))
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {o['order_number'] for o in list_res.data['results']},
            {pickup_ok.data['order_number'], legacy_cod.order_number},
        )
        detail_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': legacy_cod.order_number})
        )
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data['payment_method'], 'pay_on_delivery')

    def test_pin_zone_delivery_quotes_thresholds_tampering_snapshot_and_idempotent_replay(self):
        self.client.force_authenticate(user=self.customer.user)

        # Zero zones configured: quote explains unconfigured & checkout rejects home delivery cleanly
        unconf_quote = self.client.get(self.quote_url, {'pin_code': '560001', 'subtotal': '1999.00'})
        self.assertEqual(unconf_quote.status_code, status.HTTP_200_OK)
        self.assertFalse(unconf_quote.data['serviceable'])
        self.assertEqual(unconf_quote.data['code'], 'delivery_zones_not_configured')
        unconf_order = self.client.post(self.order_create_url, self._delivery_payload(), format='json')
        self.assertEqual(unconf_order.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('pin_code', unconf_order.data)

        # Configure nearby (Rs 49, free >= 10000), farther (Rs 149 flat), and inactive zones
        nearby_zone = DeliveryZone.objects.create(
            name='Zone A Nearby',
            slug='zone-a-nearby',
            delivery_charge=Decimal('49.00'),
            free_delivery_min_order=Decimal('10000.00'),
            estimated_delivery_text='Same / next business day',
            display_order=1,
            is_active=True,
        )
        far_zone = DeliveryZone.objects.create(
            name='Zone B Outer',
            slug='zone-b-outer',
            delivery_charge=Decimal('149.00'),
            free_delivery_min_order=None,
            estimated_delivery_text='2-4 business days',
            display_order=2,
            is_active=True,
        )
        inactive_zone = DeliveryZone.objects.create(
            name='Paused Zone C',
            slug='zone-c-paused',
            delivery_charge=Decimal('99.00'),
            is_active=False,
        )
        pin_nearby = ServiceablePinCode.objects.create(pin_code='560001', zone=nearby_zone, is_active=True)
        ServiceablePinCode.objects.create(pin_code='560099', zone=far_zone, is_active=True)
        ServiceablePinCode.objects.create(pin_code='560088', zone=nearby_zone, is_active=False)
        ServiceablePinCode.objects.create(pin_code='560077', zone=inactive_zone, is_active=True)

        # Quote validations
        q_near_paid = self.client.get(self.quote_url, {'pin_code': '560001', 'subtotal': '1999.00'})
        self.assertTrue(q_near_paid.data['serviceable'])
        self.assertEqual(q_near_paid.data['delivery_charge'], '49.00')
        self.assertFalse(q_near_paid.data['free_delivery_applied'])

        q_near_free = self.client.get(self.quote_url, {'pin_code': '560001', 'subtotal': '69999.00'})
        self.assertTrue(q_near_free.data['serviceable'])
        self.assertEqual(q_near_free.data['delivery_charge'], '0.00')
        self.assertTrue(q_near_free.data['free_delivery_applied'])

        q_far = self.client.get(self.quote_url, {'pin_code': '560099', 'subtotal': '69999.00'})
        self.assertTrue(q_far.data['serviceable'])
        self.assertEqual(q_far.data['delivery_charge'], '149.00')
        self.assertFalse(q_far.data['free_delivery_applied'])

        # Unmapped, inactive PIN, inactive zone, invalid PIN syntax -> unserviceable & 400 at checkout
        for bad_pin in ('560050', '560088', '560077'):
            q_bad = self.client.get(self.quote_url, {'pin_code': bad_pin, 'subtotal': '1999.00'})
            self.assertFalse(q_bad.data['serviceable'], bad_pin)
            ord_bad = self.client.post(
                self.order_create_url,
                self._delivery_payload(pin_code=bad_pin),
                format='json',
            )
            self.assertEqual(ord_bad.status_code, status.HTTP_400_BAD_REQUEST, bad_pin)

        q_bad_syntax = self.client.get(self.quote_url, {'pin_code': '01234', 'subtotal': '1999.00'})
        self.assertFalse(q_bad_syntax.data['serviceable'])
        self.assertEqual(q_bad_syntax.data['code'], 'invalid_pin_code')

        # Client tampering with delivery_charge/total/delivery_zone_name is ignored cleanly
        res_near = self.client.post(
            self.order_create_url,
            self._delivery_payload(
                pin_code='560001',
                delivery_charge='0.00',
                delivery_zone_name='Forged Free Zone',
                total='1.00',
            ),
            format='json',
            HTTP_IDEMPOTENCY_KEY='zone-idem-replay-1',
        )
        self.assertEqual(res_near.status_code, status.HTTP_201_CREATED, res_near.data)
        self.assertEqual(res_near.data['delivery_charge'], '49.00')
        self.assertEqual(res_near.data['delivery_zone_name'], 'Zone A Nearby')
        self.assertEqual(res_near.data['total'], '2048.00')

        order_obj = Order.objects.get(order_number=res_near.data['order_number'])
        self.assertEqual(order_obj.delivery_zone_snapshot['zone_name'], 'Zone A Nearby')
        self.assertEqual(order_obj.delivery_zone_snapshot['base_delivery_charge'], '49.00')

        # Threshold-qualified free order & outer paid order
        res_free = self.client.post(
            self.order_create_url,
            self._delivery_payload(variant=self.variant, pin_code='560001'),
            format='json',
        )
        self.assertEqual(res_free.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_free.data['delivery_charge'], '0.00')
        self.assertEqual(res_free.data['total'], '69999.00')

        res_far = self.client.post(
            self.order_create_url,
            self._delivery_payload(variant=self.variant, pin_code='560099'),
            format='json',
        )
        self.assertEqual(res_far.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_far.data['delivery_charge'], '149.00')
        self.assertEqual(res_far.data['total'], '70148.00')

        # Editing zone rate OR deactivating PIN afterward must NOT mutate snapshot AND preserves idempotent replay
        nearby_zone.delivery_charge = Decimal('299.00')
        nearby_zone.save(update_fields=['delivery_charge'])
        pin_nearby.is_active = False
        pin_nearby.save(update_fields=['is_active'])

        order_obj.refresh_from_db()
        self.assertEqual(order_obj.delivery_charge, Decimal('49.00'))
        self.assertEqual(order_obj.total, Decimal('2048.00'))

        replay_res = self.client.post(
            self.order_create_url,
            self._delivery_payload(
                pin_code='560001',
                delivery_charge='0.00',
                delivery_zone_name='Forged Free Zone',
                total='1.00',
            ),
            format='json',
            HTTP_IDEMPOTENCY_KEY='zone-idem-replay-1',
        )
        self.assertEqual(replay_res.status_code, status.HTTP_200_OK)
        self.assertEqual(replay_res.headers.get('X-Idempotent-Replay'), 'true')
        self.assertEqual(replay_res.data['order_number'], order_obj.order_number)
        self.assertEqual(replay_res.data['total'], '2048.00')

