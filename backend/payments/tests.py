import hashlib
import hmac
import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase, APITransactionTestCase
from catalogue.models import Brand, Category, Product, ProductVariant
from customers.email_otp import InMemoryEmailOTPProvider
from customers.models import Customer
from inventory.models import Inventory, InventoryMovement
from notifications.models import Notification
from orders.admin import OrderAdmin, OrderAdminForm
from orders.lifecycle import transition_order_status
from orders.models import Order
from .admin import (
    ManualUPIPaymentAdmin,
    ManualUPIPaymentAdminForm,
    ManualUPIPaymentAuditLogAdmin,
    MerchantUPIQRConfigAdmin,
    PaymentAttemptAdmin,
    WebhookEventAdmin,
    approve_selected_manual_upi_payments,
)
from .gateway import (
    PaymentGatewayError,
    RazorpayGateway,
    get_razorpay_mode,
    is_razorpay_configured,
)
from .models import (
    ManualUPIPayment,
    ManualUPIPaymentAuditLog,
    MerchantUPIQRConfig,
    PaymentAttempt,
    WebhookEvent,
)
from .security import PaymentCreateRateThrottle, PaymentManualUPIRateThrottle
from .services import (
    PaymentExpiredError,
    PaymentStateError,
    approve_manual_upi_payment,
    is_upi_qr_configured,
    normalize_upi_reference,
    reject_manual_upi_payment,
    resolve_manual_upi_recovery,
)

TEST_RAZORPAY_SETTINGS = {
    'RAZORPAY_ENABLED': True,
    'RAZORPAY_KEY_ID': 'rzp_test_isramobiles123',
    'RAZORPAY_KEY_SECRET': 'test_key_secret_for_isra_mobiles_only',
    'RAZORPAY_WEBHOOK_SECRET': 'test_webhook_secret_separate_from_key',
    'RAZORPAY_TEST_MODE_ONLY': True,
    'RAZORPAY_CURRENCY': 'INR',
    'UNPAID_ONLINE_ORDER_EXPIRY_MINUTES': 30,
}


def compute_checkout_signature(gw_order_id, gw_payment_id, secret):
    msg = f'{gw_order_id}|{gw_payment_id}'.encode('utf-8')
    return hmac.new(secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()


def compute_webhook_signature(raw_body_bytes, secret):
    return hmac.new(secret.encode('utf-8'), raw_body_bytes, hashlib.sha256).hexdigest()


@override_settings(**TEST_RAZORPAY_SETTINGS)
class RazorpayPaymentTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.brand = Brand.objects.create(name='Samsung', slug='samsung')
        self.product = Product.objects.create(
            name='Samsung Galaxy S23',
            slug='samsung-galaxy-s23',
            category=self.category,
            brand=self.brand,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S23-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Black'},
            price=Decimal('25000.00'),
            is_active=True,
        )
        self.inventory = Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=5,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='pay_admin',
            email='payadmin@example.com',
            password='unused_test_password_123',
        )

        self.order_create_url = reverse('order-create')
        self.payment_create_url = reverse('payment-create')
        self.payment_verify_url = reverse('payment-verify')
        self.payment_failure_url = reverse('payment-failure')
        self.webhook_url = reverse('payment-webhook-razorpay')

    def _create_online_order(self, *, authenticated_customer=None, quantity=1):
        if authenticated_customer is None:
            from inventory.services import reserve_stock_for_order
            from orders.models import OrderItem, OrderStatusHistory
            from orders.serializers import OrderSerializer

            subtotal = (self.variant.price * quantity).quantize(Decimal('0.01'))
            order = Order(
                customer=None,
                customer_name='Historical Guest',
                customer_mobile='9876543210',
                customer_email='amina@example.com',
                fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
                payment_method=Order.PaymentMethod.RAZORPAY,
                subtotal=subtotal,
                delivery_charge=Decimal('0.00'),
                total=subtotal,
                payment_expires_at=timezone.now() + timedelta(minutes=30),
            )
            raw_token = order.set_guest_access_token()
            order._generated_guest_access_token = raw_token
            order.save()
            OrderItem.objects.create(
                order=order,
                product=self.product,
                variant=self.variant,
                product_name=self.product.name,
                product_slug=self.product.slug,
                variant_sku=self.variant.sku,
                variant_attributes=dict(self.variant.attributes or {}),
                unit_price=self.variant.price,
                quantity=quantity,
                line_subtotal=subtotal,
            )
            reserve_stock_for_order(order, {self.variant.id: quantity})
            OrderStatusHistory.objects.create(
                order=order,
                previous_status='',
                new_status=Order.OrderStatus.PENDING,
                changed_by=None,
                note='Historical guest order fixture.',
                is_customer_visible=True,
            )
            return OrderSerializer(order, context={'include_guest_token': True}).data

        self.client.force_authenticate(user=authenticated_customer.user)
        res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'customer_email': 'amina@example.com',
                'fulfilment_method': 'store_pickup',
                'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                'pickup_time': '14:00',
                'payment_method': 'razorpay',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': quantity,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return res.data

    def test_unconfigured_or_live_key_gateway_fails_safely(self):
        with override_settings(RAZORPAY_ENABLED=False, RAZORPAY_KEY_ID='', RAZORPAY_KEY_SECRET=''):
            self.assertFalse(is_razorpay_configured())
            cfg = self.client.get(reverse('orders-config'))
            self.assertEqual(cfg.status_code, status.HTTP_200_OK)
            self.assertFalse(cfg.data['online_payment_enabled'])

            # Cannot create online order while gateway disabled
            self.client.force_authenticate(user=self.customer_a.user)
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Amina Khan',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'store_pickup',
                    'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                    'pickup_time': '14:00',
                    'payment_method': 'razorpay',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
            self.client.force_authenticate(user=None)
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('payment_method', res.data)
            self.assertEqual(Order.objects.count(), 0)

        # Live key is rejected in test-mode-only configuration
        with override_settings(
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_live_blockedkey123',
            RAZORPAY_KEY_SECRET='secret',
            RAZORPAY_TEST_MODE_ONLY=True,
        ):
            self.assertFalse(is_razorpay_configured())
            order, raw_token = self._create_online_order_direct_order()
            pay_res = self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=raw_token,
                format='json',
            )
            self.assertEqual(pay_res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def _create_online_order_direct_order(self):
        order = Order(
            customer_name='Guest Direct',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
            payment_method=Order.PaymentMethod.RAZORPAY,
            subtotal=Decimal('25000.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('25000.00'),
        )
        raw_token = order.set_guest_access_token()
        order.save()
        return order, raw_token

    def test_payment_creation_uses_server_total_prevents_duplicates_and_hides_secrets(self):
        guest_order_data = self._create_online_order(authenticated_customer=None, quantity=2)
        order_number = guest_order_data['order_number']
        guest_token = guest_order_data['guest_access_token']
        self.assertTrue(guest_token)

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 2)

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={
                'id': 'order_RzpTest001',
                'amount': 5000000,
                'currency': 'INR',
                'status': 'created',
            },
        ) as mock_gw_create:
            # Passing fake amount from client must be completely ignored
            create_res = self.client.post(
                self.payment_create_url,
                {'order_number': order_number, 'amount': 100},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        mock_gw_create.assert_called_once()
        call_kwargs = mock_gw_create.call_args.kwargs
        self.assertEqual(call_kwargs['amount_paise'], 5000000)
        self.assertEqual(call_kwargs['currency'], 'INR')

        self.assertEqual(create_res.data['gateway_order_id'], 'order_RzpTest001')
        self.assertEqual(create_res.data['amount_paise'], 5000000)
        self.assertEqual(create_res.data['amount'], '50000.00')
        self.assertEqual(create_res.data['key_id'], TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_ID'])
        raw_body_str = create_res.content.decode('utf-8')
        self.assertNotIn(TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'], raw_body_str)
        self.assertNotIn(TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'], raw_body_str)

        # Calling /create/ again while active attempt exists reuses the attempt cleanly
        with patch.object(RazorpayGateway, 'create_gateway_order') as mock_reuse:
            second_res = self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
        self.assertEqual(second_res.status_code, status.HTTP_200_OK)
        self.assertTrue(second_res.data['reused'])
        mock_reuse.assert_not_called()
        self.assertEqual(PaymentAttempt.objects.filter(order__order_number=order_number).count(), 1)

        # Stock reservation was NOT duplicated
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 2)
        self.assertEqual(self.inventory.on_hand_stock, 5)

    def test_guest_and_authenticated_access_controls(self):
        guest_order = self._create_online_order(authenticated_customer=None)
        auth_order = self._create_online_order(authenticated_customer=self.customer_a)
        self.client.force_authenticate(user=None)

        # Guest without token rejected by /create/, /verify/, and /status/
        res_no_token = self.client.post(
            self.payment_create_url,
            {'order_number': guest_order['order_number']},
            format='json',
        )
        self.assertEqual(res_no_token.status_code, status.HTTP_403_FORBIDDEN)

        res_bad_token = self.client.get(
            reverse('payment-order-status', kwargs={'order_number': guest_order['order_number']}),
            HTTP_X_ORDER_ACCESS_TOKEN='wrong-token',
        )
        self.assertEqual(res_bad_token.status_code, status.HTTP_403_FORBIDDEN)

        # Customer B cannot access Customer A's order payment
        self.client.force_authenticate(user=self.customer_b.user)
        res_other_cust = self.client.post(
            self.payment_create_url,
            {'order_number': auth_order['order_number']},
            format='json',
        )
        self.assertEqual(res_other_cust.status_code, status.HTTP_403_FORBIDDEN)

        # Customer A's MyOrders endpoints never expose guest_access_token or hash
        self.client.force_authenticate(user=self.customer_a.user)
        my_detail = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': auth_order['order_number']})
        )
        self.assertEqual(my_detail.status_code, status.HTTP_200_OK)
        self.assertNotIn('guest_access_token', my_detail.data)
        self.assertNotIn('guest_access_token_hash', my_detail.data)

    def test_signature_verification_amount_currency_order_mismatch_and_idempotency(self):
        order_data = self._create_online_order(authenticated_customer=self.customer_a)
        order_number = order_data['order_number']
        self.client.force_authenticate(user=self.customer_a.user)

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpVerify1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(self.payment_create_url, {'order_number': order_number}, format='json')

        # 1. Invalid signature rejected
        bad_sig_res = self.client.post(
            self.payment_verify_url,
            {
                'order_number': order_number,
                'razorpay_order_id': 'order_RzpVerify1',
                'razorpay_payment_id': 'pay_Rzp111',
                'razorpay_signature': 'invalid_sig',
            },
            format='json',
        )
        self.assertEqual(bad_sig_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PENDING)

        # 2. Wrong gateway order ID rejected
        wrong_order_res = self.client.post(
            self.payment_verify_url,
            {
                'order_number': order_number,
                'razorpay_order_id': 'order_Wrong999',
                'razorpay_payment_id': 'pay_Rzp111',
                'razorpay_signature': compute_checkout_signature(
                    'order_Wrong999', 'pay_Rzp111', TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET']
                ),
            },
            format='json',
        )
        self.assertEqual(wrong_order_res.status_code, status.HTTP_400_BAD_REQUEST)

        valid_sig = compute_checkout_signature(
            'order_RzpVerify1', 'pay_Rzp111', TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET']
        )

        # 3. Gateway returns incorrect amount -> rejected cleanly and order remains unpaid
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_Rzp111',
                'order_id': 'order_RzpVerify1',
                'amount': 10000,
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            bad_amt = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpVerify1',
                    'razorpay_payment_id': 'pay_Rzp111',
                    'razorpay_signature': valid_sig,
                },
                format='json',
            )
        self.assertEqual(bad_amt.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PENDING)

        # 4. Authorized-only payment does NOT mark order Paid or deduct stock
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_Rzp111',
                'order_id': 'order_RzpVerify1',
                'amount': 2500000,
                'currency': 'INR',
                'status': 'authorized',
            },
        ):
            auth_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpVerify1',
                    'razorpay_payment_id': 'pay_Rzp111',
                    'razorpay_signature': valid_sig,
                },
                format='json',
            )
        self.assertEqual(auth_res.status_code, status.HTTP_200_OK)
        self.assertFalse(auth_res.data['captured'])
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PENDING)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 5)
        self.assertEqual(self.inventory.reserved_stock, 1)

        # 5. Captured payment marks order Paid without deducting physical stock prematurely
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_Rzp111',
                'order_id': 'order_RzpVerify1',
                'amount': 2500000,
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            ok_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpVerify1',
                    'razorpay_payment_id': 'pay_Rzp111',
                    'razorpay_signature': valid_sig,
                },
                format='json',
            )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)
        self.assertTrue(ok_res.data['verified'])
        self.assertTrue(ok_res.data['captured'])
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PAID)

        # Physical stock still not deducted prematurely until shipped/picked up
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 5)
        self.assertEqual(self.inventory.reserved_stock, 1)

        # 6. Duplicate verification is idempotent
        dup_res = self.client.post(
            self.payment_verify_url,
            {
                'order_number': order_number,
                'razorpay_order_id': 'order_RzpVerify1',
                'razorpay_payment_id': 'pay_Rzp111',
                'razorpay_signature': valid_sig,
            },
            format='json',
        )
        self.assertEqual(dup_res.status_code, status.HTTP_200_OK)
        self.assertTrue(dup_res.data['idempotent'])

    def test_webhook_signature_captured_dedup_failure_and_retry(self):
        order_data = self._create_online_order(authenticated_customer=None)
        order_number = order_data['order_number']
        guest_token = order_data['guest_access_token']

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpWh1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        fail_body = json.dumps({
            'event': 'payment.failed',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_Fail1',
                        'order_id': 'order_RzpWh1',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'failed',
                        'error_code': 'BAD_REQUEST_ERROR',
                        'error_description': 'Insufficient funds',
                    }
                }
            },
        }).encode('utf-8')

        # Webhook signed with key_secret (wrong secret!) OR arbitrary signature MUST fail
        wrong_sig = compute_webhook_signature(fail_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'])
        bad_wh = self.client.post(
            self.webhook_url,
            data=fail_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=wrong_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_fail_1',
        )
        self.assertEqual(bad_wh.status_code, 400)

        # Valid webhook failure marks PaymentAttempt & Order FAILED without releasing reserved stock
        good_fail_sig = compute_webhook_signature(fail_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        ok_fail_wh = self.client.post(
            self.webhook_url,
            data=fail_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=good_fail_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_fail_1',
        )
        self.assertEqual(ok_fail_wh.status_code, 200)
        order = Order.objects.get(order_number=order_number)
        self.assertEqual(order.payment_status, Order.PaymentStatus.FAILED)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 1)

        # Retry creates a fresh second PaymentAttempt safely
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpWh2', 'amount': 2500000, 'currency': 'INR'},
        ):
            retry_res = self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(PaymentAttempt.objects.filter(order=order).count(), 2)

        # Captured webhook completes payment and duplicate delivery is ignored safely
        cap_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_Cap2',
                        'order_id': 'order_RzpWh2',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        cap_sig = compute_webhook_signature(cap_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        cap_res1 = self.client.post(
            self.webhook_url,
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=cap_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_cap_2',
        )
        self.assertEqual(cap_res1.status_code, 200)
        self.assertEqual(cap_res1.json()['status'], 'processed')

        cap_res2 = self.client.post(
            self.webhook_url,
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=cap_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_cap_2',
        )
        self.assertEqual(cap_res2.status_code, 200)
        self.assertEqual(cap_res2.json()['status'], 'duplicate_ignored')
        self.assertEqual(WebhookEvent.objects.filter(event_id='evt_cap_2').count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)

    def test_expired_unpaid_order_releases_stock_blocks_fulfillment_and_flags_late_capture(self):
        order_data = self._create_online_order(authenticated_customer=None)
        order = Order.objects.get(order_number=order_data['order_number'])
        guest_token = order_data['guest_access_token']

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpExp1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        # Move payment window into the past
        order.payment_expires_at = timezone.now() - timedelta(minutes=5)
        order.save(update_fields=['payment_expires_at'])

        # Lifecycle blocks confirming unpaid/expired online order
        with self.assertRaises(ValidationError):
            transition_order_status(order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)

        # Management command expires order & releases stock
        call_command('expire_unpaid_orders')
        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(order.stock_state, Order.StockState.RELEASED)
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(self.inventory.available_stock, 5)

        # Subsequent /create/ blocked cleanly
        blocked_create = self.client.post(
            self.payment_create_url,
            {'order_number': order.order_number},
            HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
            format='json',
        )
        self.assertEqual(blocked_create.status_code, status.HTTP_400_BAD_REQUEST)

        # Late captured webhook flags attempt NEEDS_RECOVERY without re-enabling cancelled order
        late_cap = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_LateCap',
                        'order_id': 'order_RzpExp1',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        late_sig = compute_webhook_signature(late_cap, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        late_res = self.client.post(
            self.webhook_url,
            data=late_cap,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=late_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_late_cap',
        )
        self.assertEqual(late_res.status_code, 200)
        self.assertEqual(late_res.json()['status'], 'needs_recovery')
        attempt = PaymentAttempt.objects.get(gateway_order_id='order_RzpExp1')
        self.assertEqual(attempt.status, PaymentAttempt.Status.NEEDS_RECOVERY)
        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)

    def test_admin_cannot_manually_mark_payment_paid_and_payment_admins_are_readonly(self):
        order_data = self._create_online_order(authenticated_customer=self.customer_a)
        order = Order.objects.get(order_number=order_data['order_number'])
        form = OrderAdminForm(instance=order)
        self.assertNotIn('payment_status', form.fields)

        rf = RequestFactory()
        request = rf.get('/admin/')
        request.user = self.admin_user

        pa_admin = PaymentAttemptAdmin(PaymentAttempt, AdminSite())
        self.assertFalse(pa_admin.has_add_permission(request))
        self.assertFalse(pa_admin.has_change_permission(request))
        self.assertFalse(pa_admin.has_delete_permission(request))

        wh_admin = WebhookEventAdmin(WebhookEvent, AdminSite())
        self.assertFalse(wh_admin.has_add_permission(request))
        self.assertFalse(wh_admin.has_change_permission(request))
        self.assertFalse(wh_admin.has_delete_permission(request))

    @override_settings(
        EMAIL_OTP_DELIVERY_BACKEND='in_memory',
        SHOP_OWNER_EMAIL='owner@isramobiles.test',
    )
    def test_online_payment_capture_emails_customer_and_owner_once(self):
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            order_data = self._create_online_order(authenticated_customer=None)
        # Unpaid online order does not prematurely send confirmation emails
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

        order_number = order_data['order_number']
        guest_token = order_data['guest_access_token']

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpMail1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        sig = compute_checkout_signature(
            'order_RzpMail1',
            'pay_Mail1',
            TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'],
        )
        with (
            patch.object(
                RazorpayGateway,
                'fetch_payment',
                return_value={
                    'id': 'pay_Mail1',
                    'order_id': 'order_RzpMail1',
                    'amount': 2500000,
                    'currency': 'INR',
                    'status': 'captured',
                },
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            verify_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpMail1',
                    'razorpay_payment_id': 'pay_Mail1',
                    'razorpay_signature': sig,
                },
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
            self.assertEqual(verify_res.status_code, status.HTTP_200_OK)

            # Duplicate verify & webhook replay must not send extra emails
            self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpMail1',
                    'razorpay_payment_id': 'pay_Mail1',
                    'razorpay_signature': sig,
                },
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)
        self.assertEqual(
            [mail['to'] for mail in InMemoryEmailOTPProvider.outbox],
            ['amina@example.com', 'owner@isramobiles.test'],
        )
        for mail in InMemoryEmailOTPProvider.outbox:
            self.assertIn(order_number, mail['subject'] + mail['text'])
            self.assertIn('Paid', mail['text'])

    def test_live_razorpay_mode_controls_and_debug_safety(self):
        # Invalid key prefix must never report configured
        with override_settings(
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='invalid_key_prefix',
            RAZORPAY_KEY_SECRET='secret',
            RAZORPAY_TEST_MODE_ONLY=False,
        ):
            self.assertFalse(is_razorpay_configured())
            self.assertIsNone(get_razorpay_mode())

        # Live keys remain blocked if DEBUG=True even when RAZORPAY_TEST_MODE_ONLY=False
        with override_settings(
            DEBUG=True,
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_live_isramobiles123',
            RAZORPAY_KEY_SECRET='live_secret',
            RAZORPAY_TEST_MODE_ONLY=False,
        ):
            self.assertFalse(is_razorpay_configured())
            self.assertIsNone(get_razorpay_mode())

        # Live keys activate cleanly ONLY when DEBUG=False and RAZORPAY_TEST_MODE_ONLY=False
        with override_settings(
            DEBUG=False,
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_live_isramobiles123',
            RAZORPAY_KEY_SECRET='live_secret',
            RAZORPAY_TEST_MODE_ONLY=False,
        ):
            self.assertTrue(is_razorpay_configured())
            self.assertEqual(get_razorpay_mode(), 'live')
            cfg = self.client.get(reverse('orders-config'))
            self.assertEqual(cfg.status_code, status.HTTP_200_OK)
            self.assertTrue(cfg.data['online_payment_enabled'])
            self.assertEqual(cfg.data['online_payment_mode'], 'live')
            self.assertNotIn('live_secret', cfg.content.decode('utf-8'))

    def test_gateway_id_path_injection_and_malformed_signature_blocked(self):
        order_data = self._create_online_order(authenticated_customer=self.customer_a)
        order_number = order_data['order_number']
        self.client.force_authenticate(user=self.customer_a.user)

        for bad_payment_id in ('../orders', 'pay_123?refund=1', 'pay_123/capture', 'pay 123'):
            res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpSafe1',
                    'razorpay_payment_id': bad_payment_id,
                    'razorpay_signature': 'a' * 64,
                },
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        gateway = RazorpayGateway()
        with self.assertRaises(PaymentGatewayError):
            gateway.fetch_payment('../orders')

    def test_payment_endpoint_rate_limiting_and_webhook_size_guard(self):
        order_data = self._create_online_order(authenticated_customer=self.customer_a)
        order_number = order_data['order_number']
        self.client.force_authenticate(user=self.customer_a.user)

        with (
            patch.object(PaymentCreateRateThrottle, 'get_rate', return_value='2/hour'),
            patch.object(
                RazorpayGateway,
                'create_gateway_order',
                return_value={'id': 'order_RzpThrottle1', 'amount': 2500000, 'currency': 'INR'},
            ),
        ):
            r1 = self.client.post(self.payment_create_url, {'order_number': order_number}, format='json')
            r2 = self.client.post(self.payment_create_url, {'order_number': order_number}, format='json')
            r3 = self.client.post(self.payment_create_url, {'order_number': order_number}, format='json')

        self.assertIn(r1.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED))
        self.assertIn(r2.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED))
        self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        oversized_body = b'{' + b' ' * 270000 + b'}'
        big_wh = self.client.post(
            self.webhook_url,
            data=oversized_body,
            content_type='application/json',
        )
        self.assertEqual(big_wh.status_code, 413)


_TEST_PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00'
    b'\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82'
)


class ManualUPIQRPaymentTests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._temp_media.name)
        self._media_override.enable()

        self.category = Category.objects.create(name='Smartphones', slug='smartphones-upi')
        self.brand = Brand.objects.create(name='Nothing', slug='nothing-upi')
        self.product = Product.objects.create(
            name='Nothing Phone 2a',
            slug='nothing-phone-2a-upi',
            category=self.category,
            brand=self.brand,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='NP2A-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Black'},
            price=Decimal('19999.00'),
            is_active=True,
        )
        self.inventory = Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=4,
            reserved_stock=0,
            low_stock_threshold=1,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_a.email = 'buyer@gmail.com'
        self.customer_a.save()
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')

        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='upi_admin',
            email='upiadmin@isramobiles.test',
            password='unused_test_password_123',
        )
        self.non_staff_user = self.customer_a.user
        from orders.models import DeliveryZone, ServiceablePinCode

        upi_zone = DeliveryZone.objects.create(
            name='UPI Pune Test Zone',
            slug='upi-pune-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='411001', zone=upi_zone, is_active=True)

        self.order_create_url = reverse('order-create')
        self.submit_utr_url = reverse('payment-upi-qr-submit-utr')

    def tearDown(self):
        self._media_override.disable()
        self._temp_media.cleanup()
        super().tearDown()

    def _create_qr_config(self, *, merchant_name='ISRA MOBILES', upi_id='isramobiles@ybl', is_active=True):
        return MerchantUPIQRConfig.objects.create(
            label='Store Desk PhonePe QR',
            merchant_name=merchant_name,
            upi_id=upi_id,
            qr_image=SimpleUploadedFile('phonepe-qr.png', _TEST_PNG_BYTES, content_type='image/png'),
            is_active=is_active,
            updated_by=self.admin_user,
        )

    def _create_upi_order(self, *, authenticated_customer=None, quantity=1, total_override=None):
        if authenticated_customer is None:
            from inventory.services import reserve_stock_for_order
            from orders.models import OrderItem, OrderStatusHistory
            from orders.serializers import OrderSerializer

            subtotal = (self.variant.price * quantity).quantize(Decimal('0.01'))
            order = Order(
                customer=None,
                customer_name='Historical Guest',
                customer_mobile='9876543210',
                customer_email='amina@gmail.com',
                fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
                payment_method=Order.PaymentMethod.UPI_QR,
                building_details='Flat 12',
                street_locality='Station Road',
                area='Camp',
                city='Pune',
                state='Maharashtra',
                pin_code='411001',
                subtotal=subtotal,
                delivery_charge=None,
                total=subtotal,
                payment_expires_at=timezone.now() + timedelta(minutes=60),
            )
            raw_token = order.set_guest_access_token()
            order._generated_guest_access_token = raw_token
            order.save()
            OrderItem.objects.create(
                order=order,
                product=self.product,
                variant=self.variant,
                product_name=self.product.name,
                product_slug=self.product.slug,
                variant_sku=self.variant.sku,
                variant_attributes=dict(self.variant.attributes or {}),
                unit_price=self.variant.price,
                quantity=quantity,
                line_subtotal=subtotal,
            )
            reserve_stock_for_order(order, {self.variant.id: quantity})
            OrderStatusHistory.objects.create(
                order=order,
                previous_status='',
                new_status=Order.OrderStatus.PENDING,
                changed_by=None,
                note='Historical guest order fixture.',
                is_customer_visible=True,
            )
            return OrderSerializer(order, context={'include_guest_token': True}).data

        self.client.force_authenticate(user=authenticated_customer.user)

        payload = {
            'customer_name': 'Amina Khan',
            'customer_mobile': '9876543210',
            'customer_email': 'amina@gmail.com',
            'fulfilment_method': 'home_delivery',
            'payment_method': 'upi_qr',
            'building_details': 'Flat 12',
            'street_locality': 'Station Road',
            'area': 'Camp',
            'city': 'Pune',
            'state': 'Maharashtra',
            'pin_code': '411001',
            'items': [
                {
                    'product_id': self.product.id,
                    'variant_id': self.variant.id,
                    'quantity': quantity,
                }
            ],
        }
        if total_override is not None:
            payload['total'] = total_override

        res = self.client.post(self.order_create_url, payload, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return res.data

    def test_unconfigured_qr_blocks_upi_orders_and_admin_activation_enables_live_config(self):
        self.assertFalse(is_upi_qr_configured())
        cfg_before = self.client.get(reverse('orders-config'))
        self.assertEqual(cfg_before.status_code, status.HTTP_200_OK)
        self.assertFalse(cfg_before.data['upi_qr_enabled'])
        self.assertEqual(cfg_before.data['upi_qr_image_url'], '')

        self.client.force_authenticate(user=self.customer_a.user)
        blocked = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Auth Buyer',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                'pickup_time': '14:00',
                'payment_method': 'upi_qr',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.client.force_authenticate(user=None)
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('payment_method', blocked.data)
        self.assertEqual(Order.objects.count(), 0)

        # Save active QR through Admin workflow (without redeploy)
        admin_inst = MerchantUPIQRConfigAdmin(MerchantUPIQRConfig, AdminSite())
        rf = RequestFactory()
        req = rf.post('/admin/payments/merchantupiqrconfig/')
        req.user = self.admin_user
        first_cfg = MerchantUPIQRConfig(
            label='Old Desk QR',
            merchant_name='ISRA OLD',
            upi_id='old@ybl',
            qr_image=SimpleUploadedFile('old.png', _TEST_PNG_BYTES, content_type='image/png'),
            is_active=True,
        )
        admin_inst.save_model(req, first_cfg, form=None, change=False)
        self.assertEqual(first_cfg.updated_by, self.admin_user)

        second_cfg = self._create_qr_config(merchant_name='ISRA MOBILES OFFICIAL', upi_id='isramobiles@ybl')
        first_cfg.refresh_from_db()
        self.assertFalse(first_cfg.is_active)
        self.assertTrue(second_cfg.is_active)
        self.assertTrue(is_upi_qr_configured())

        cfg_after = self.client.get(reverse('orders-config'))
        self.assertEqual(cfg_after.status_code, status.HTTP_200_OK)
        self.assertTrue(cfg_after.data['upi_qr_enabled'])
        self.assertEqual(cfg_after.data['upi_qr_merchant_name'], 'ISRA MOBILES OFFICIAL')
        self.assertEqual(cfg_after.data['upi_qr_vpa'], 'isramobiles@ybl')
        self.assertIn('payment_qr', cfg_after.data['upi_qr_image_url'])

    def test_flexible_utr_validation_never_auto_marks_paid_and_enforces_db_uniqueness(self):
        self._create_qr_config()
        order_data = self._create_upi_order(authenticated_customer=None, total_override='1.00')
        order_number = order_data['order_number']
        guest_token = order_data['guest_access_token']
        self.assertEqual(Decimal(order_data['total']), Decimal('19999.00'))

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 1)

        # Invalid/placeholder UTRs fail validation
        for bad_utr in ('', '1234', 'PAIDNOWW', '000000000000', 'SHORT1'):
            bad_res = self.client.post(
                self.submit_utr_url,
                {'order_number': order_number, 'utr_number': bad_utr},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
            self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST, bad_utr)

        # Alphanumeric PhonePe-style transaction IDs and spaced 12-digit UTRs both normalize cleanly
        self.assertEqual(normalize_upi_reference(' 4360 1234 5678 '), '436012345678')
        phonepe_ref = 't26122615309988776655'
        with override_settings(
            EMAIL_OTP_DELIVERY_BACKEND='in_memory',
            SHOP_OWNER_EMAIL='owner@isramobiles.test',
        ):
            with self.captureOnCommitCallbacks(execute=True):
                sub_res = self.client.post(
                    self.submit_utr_url,
                    {
                        'order_number': order_number,
                        'utr_number': f' {phonepe_ref} ',
                        'payer_note': 'Paid from PhonePe',
                        'payment_status': 'paid',  # client tamper attempt ignored
                    },
                    HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                    format='json',
                )

        self.assertEqual(sub_res.status_code, status.HTTP_201_CREATED, sub_res.data)
        self.assertEqual(sub_res.data['payment_status'], Order.PaymentStatus.PENDING_VERIFICATION)
        self.assertEqual(sub_res.data['manual_upi_payment']['status'], ManualUPIPayment.Status.PENDING_VERIFICATION)
        self.assertEqual(sub_res.data['manual_upi_payment']['utr_number'], phonepe_ref.upper())
        self.assertEqual(Decimal(sub_res.data['manual_upi_payment']['expected_amount']), Decimal('19999.00'))
        self.assertNotIn('review_note', sub_res.data['manual_upi_payment'])

        order = Order.objects.get(order_number=order_number)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING_VERIFICATION)
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)

        # Owner receives action-required alert email (NOT "Paid" confirmation!)
        owner_alerts = [m for m in InMemoryEmailOTPProvider.outbox if m['to'] == 'owner@isramobiles.test']
        self.assertEqual(len(owner_alerts), 1)
        self.assertIn(phonepe_ref.upper(), owner_alerts[0]['text'])

        # Same order cannot submit another UTR while one is Pending Verification
        dup_same_order = self.client.post(
            self.submit_utr_url,
            {'order_number': order_number, 'utr_number': '436012345678'},
            HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
            format='json',
        )
        self.assertEqual(dup_same_order.status_code, status.HTTP_409_CONFLICT)

        # Second order CANNOT reuse the same UTR (API returns 409 AND DB constraint forbids it)
        second_order = self._create_upi_order(authenticated_customer=self.customer_a)
        dup_other_order = self.client.post(
            self.submit_utr_url,
            {'order_number': second_order['order_number'], 'utr_number': phonepe_ref.upper()},
            format='json',
        )
        self.assertEqual(dup_other_order.status_code, status.HTTP_409_CONFLICT)

        with self.assertRaises(IntegrityError):
            ManualUPIPayment.objects.create(
                order=Order.objects.get(order_number=second_order['order_number']),
                utr_number=phonepe_ref.upper(),
                expected_amount=Decimal('19999.00'),
                status=ManualUPIPayment.Status.PENDING_VERIFICATION,
            )

    def test_order_access_controls_and_utr_rate_limiting(self):
        self._create_qr_config()
        guest_order = self._create_upi_order(authenticated_customer=None)
        auth_order = self._create_upi_order(authenticated_customer=self.customer_a)

        self.client.force_authenticate(user=None)
        no_tok = self.client.post(
            self.submit_utr_url,
            {'order_number': guest_order['order_number'], 'utr_number': '436099887766'},
            format='json',
        )
        self.assertEqual(no_tok.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.customer_b.user)
        wrong_user = self.client.post(
            self.submit_utr_url,
            {'order_number': auth_order['order_number'], 'utr_number': '436099887766'},
            format='json',
        )
        self.assertEqual(wrong_user.status_code, status.HTTP_403_FORBIDDEN)

        cache.clear()
        self.client.force_authenticate(user=self.customer_a.user)
        with patch.object(PaymentManualUPIRateThrottle, 'get_rate', return_value='1/hour'):
            r1 = self.client.post(
                self.submit_utr_url,
                {'order_number': auth_order['order_number'], 'utr_number': '436011112222'},
                format='json',
            )
            r2 = self.client.post(
                self.submit_utr_url,
                {'order_number': auth_order['order_number'], 'utr_number': '436011113333'},
                format='json',
            )
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r2.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_lifecycle_blocks_fulfilment_until_authorised_admin_verifies_and_logs_audit(self):
        self._create_qr_config()
        order_data = self._create_upi_order(authenticated_customer=self.customer_a)
        order_number = order_data['order_number']
        self.client.force_authenticate(user=self.customer_a.user)

        sub_res = self.client.post(
            self.submit_utr_url,
            {'order_number': order_number, 'utr_number': '436055667788'},
            format='json',
        )
        self.assertEqual(sub_res.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=order_number)
        submission = order.manual_upi_payments.get()

        # Fulfilment MUST remain blocked while Pending Verification (inventory stays reserved, not deducted)
        with self.assertRaises(ValidationError):
            transition_order_status(order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 1)

        # Non-staff user MUST NEVER approve or reject manual UPI payments
        with self.assertRaises(PermissionDenied):
            approve_manual_upi_payment(submission, admin_user=self.non_staff_user)
        with self.assertRaises(PermissionDenied):
            reject_manual_upi_payment(
                submission,
                admin_user=self.non_staff_user,
                rejection_reason='Not allowed',
            )

        # Authorised admin verifies against merchant account via Admin form
        upi_admin = ManualUPIPaymentAdmin(ManualUPIPayment, AdminSite())
        rf = RequestFactory()
        req = rf.post('/admin/payments/manualupipayment/')
        req.user = self.admin_user

        form = ManualUPIPaymentAdminForm(
            data={
                'verification_decision': 'approve_paid',
                'reconciliation_note': 'Matched Rs 19,999.00 on PhonePe Business UTR 436055667788.',
            },
            instance=submission,
        )
        self.assertTrue(form.is_valid(), form.errors)

        with override_settings(
            EMAIL_OTP_DELIVERY_BACKEND='in_memory',
            SHOP_OWNER_EMAIL='owner@isramobiles.test',
        ):
            with self.captureOnCommitCallbacks(execute=True):
                with patch('payments.admin.messages.success'):
                    upi_admin.save_model(req, submission, form, change=True)

        order.refresh_from_db()
        submission.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(submission.status, ManualUPIPayment.Status.VERIFIED)
        self.assertEqual(submission.reviewed_by, self.admin_user)
        self.assertIsNotNone(submission.reviewed_at)

        # Audit log created & append-only
        logs = list(submission.audit_logs.all())
        self.assertEqual([log.action for log in logs], ['utr_submitted', 'approved_paid'])
        self.assertEqual(logs[1].actor, self.admin_user)
        logs[1].note = 'Tamper attempt'
        with self.assertRaises(ValueError):
            logs[1].save()

        # Customer receives in-app notification & confirmation emails
        self.assertTrue(
            Notification.objects.filter(
                customer=self.customer_a,
                order=order,
                notification_type=Notification.NotificationType.PAYMENT_CAPTURED,
            ).exists()
        )
        self.assertFalse(upi_admin.has_add_permission(req))
        self.assertFalse(upi_admin.has_delete_permission(req, submission))
        log_admin = ManualUPIPaymentAuditLogAdmin(ManualUPIPaymentAuditLog, AdminSite())
        self.assertFalse(log_admin.has_change_permission(req, logs[0]))

        # Fulfilment & stock deduction now succeed cleanly after genuine verification!
        transition_order_status(order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)
        transition_order_status(order, Order.OrderStatus.PROCESSING, changed_by=self.admin_user)
        transition_order_status(order, Order.OrderStatus.SHIPPED, changed_by=self.admin_user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 3)
        self.assertEqual(self.inventory.reserved_stock, 0)

    def test_admin_rejection_resubmission_and_order_cancellation_release_stock(self):
        self._create_qr_config()
        order_data = self._create_upi_order(authenticated_customer=self.customer_a)
        order_number = order_data['order_number']
        self.client.force_authenticate(user=self.customer_a.user)

        wrong_utr = '436000001111'
        self.client.post(
            self.submit_utr_url,
            {'order_number': order_number, 'utr_number': wrong_utr},
            format='json',
        )
        order = Order.objects.get(order_number=order_number)
        sub1 = order.manual_upi_payments.get()

        # Reject bogus/unmatched UTR cleanly
        reject_manual_upi_payment(
            sub1,
            admin_user=self.admin_user,
            rejection_reason='UTR not found in PhonePe Business settlement.',
            review_note='INTERNAL: Checked statement 15:40, no match.',
        )
        order.refresh_from_db()
        sub1.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.FAILED)
        self.assertEqual(sub1.status, ManualUPIPayment.Status.REJECTED)

        # Internal review_note must NEVER leak in My Orders or Payment Status APIs
        detail_res = self.client.get(reverse('my-orders-detail', kwargs={'order_number': order_number}))
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertNotIn('INTERNAL', str(detail_res.data))
        self.assertEqual(detail_res.data['latest_manual_upi']['rejection_reason'], 'UTR not found in PhonePe Business settlement.')

        # Resubmitting that same rejected UTR on this order is blocked, while a corrected UTR works
        retry_same = self.client.post(
            self.submit_utr_url,
            {'order_number': order_number, 'utr_number': wrong_utr},
            format='json',
        )
        self.assertEqual(retry_same.status_code, status.HTTP_400_BAD_REQUEST)

        corrected_res = self.client.post(
            self.submit_utr_url,
            {'order_number': order_number, 'utr_number': '436022223333'},
            format='json',
        )
        self.assertEqual(corrected_res.status_code, status.HTTP_201_CREATED)

        # Cancelling unpaid pending-verification order expires the submission and releases reserved stock
        transition_order_status(order, Order.OrderStatus.CANCELLED, changed_by=self.admin_user)
        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(order.stock_state, Order.StockState.RELEASED)
        latest_sub = order.manual_upi_payments.first()
        self.assertEqual(latest_sub.status, ManualUPIPayment.Status.EXPIRED)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(self.inventory.on_hand_stock, 4)

        # Admin bulk action test on fresh order
        order2_data = self._create_upi_order(authenticated_customer=self.customer_a)
        self.client.post(
            self.submit_utr_url,
            {'order_number': order2_data['order_number'], 'utr_number': 'T2612269998887776'},
            format='json',
        )
        sub2 = ManualUPIPayment.objects.get(order__order_number=order2_data['order_number'])
        rf = RequestFactory()
        req = rf.post('/admin/payments/manualupipayment/')
        req.user = self.admin_user
        upi_admin = ManualUPIPaymentAdmin(ManualUPIPayment, AdminSite())
        with patch.object(upi_admin, 'message_user'):
            approve_selected_manual_upi_payments(
                upi_admin,
                req,
                ManualUPIPayment.objects.filter(pk=sub2.pk),
            )
        sub2.refresh_from_db()
        self.assertEqual(sub2.status, ManualUPIPayment.Status.VERIFIED)

    def test_merchant_qr_uses_cloudinary_media_storage_and_renders_admin_preview(self):
        from core.storage import CloudinaryMediaStorage

        storage = CloudinaryMediaStorage(
            cloud_name='demo-cloud',
            api_key='demo-key',
            api_secret='demo-secret',
            folder='isra_mobiles',
        )
        uploaded_public_ids = []

        class FakeUploader:
            @staticmethod
            def upload(_stream, public_id='', **_kwargs):
                uploaded_public_ids.append(public_id)
                return {'public_id': public_id, 'format': 'png'}

        class FakeUtils:
            @staticmethod
            def cloudinary_url(name, **_kwargs):
                return f'https://res.cloudinary.com/demo-cloud/image/upload/{name}', {}

        qr_field = MerchantUPIQRConfig._meta.get_field('qr_image')
        original_storage = qr_field.storage
        try:
            qr_field.storage = storage
            with patch.object(
                CloudinaryMediaStorage,
                '_get_cloudinary',
                return_value=(object(), FakeUploader, FakeUtils),
            ):
                cfg = MerchantUPIQRConfig.objects.create(
                    label='Cloudinary Live QR',
                    merchant_name='ISRA MOBILES STORE',
                    upi_id='isramobiles@ybl',
                    qr_image=SimpleUploadedFile('store-qr.png', _TEST_PNG_BYTES, content_type='image/png'),
                    is_active=True,
                )
                cfg.refresh_from_db()
                self.assertEqual(len(uploaded_public_ids), 1)
                self.assertTrue(uploaded_public_ids[0].startswith('isra_mobiles/payment_qr/'))

                cfg_res = self.client.get(reverse('orders-config'))
                self.assertEqual(cfg_res.status_code, status.HTTP_200_OK)
                self.assertTrue(cfg_res.data['upi_qr_enabled'])
                self.assertTrue(
                    cfg_res.data['upi_qr_image_url'].startswith('https://res.cloudinary.com/demo-cloud/image/upload/')
                )

                qr_admin = MerchantUPIQRConfigAdmin(MerchantUPIQRConfig, AdminSite())
                self.assertIn('res.cloudinary.com/demo-cloud', qr_admin.qr_preview(cfg))
                self.assertIn('res.cloudinary.com/demo-cloud', qr_admin.qr_thumbnail(cfg))
        finally:
            qr_field.storage = original_storage

    def test_manual_upi_critical_inventory_rules_for_delivery_and_pickup(self):
        self._create_qr_config()
        product_url = reverse('product-detail', kwargs={'slug': self.product.slug})

        # Initial availability = 4
        init_res = self.client.get(product_url)
        self.assertEqual(init_res.status_code, status.HTTP_200_OK)
        self.assertEqual(init_res.data['variants'][0]['available_stock'], 4)

        # Rule 1 & 9: Home delivery UPI QR order reserves atomically & excludes reserved from availability
        order_data = self._create_upi_order(authenticated_customer=self.customer_a, quantity=2)
        order = Order.objects.get(order_number=order_data['order_number'])
        self.assertIsNotNone(order.payment_expires_at)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 2)
        self.assertEqual(self.inventory.available_stock, 2)
        self.assertEqual(order.stock_state, Order.StockState.RESERVED)

        after_reserve_res = self.client.get(product_url)
        self.assertEqual(after_reserve_res.data['variants'][0]['available_stock'], 2)

        # Cannot oversell remaining available stock (only 2 left, requesting 3 must fail)
        oversell_res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Oversell Attempt',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                'pickup_time': '14:00',
                'payment_method': 'upi_qr',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 3}],
            },
            format='json',
        )
        self.assertEqual(oversell_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Rule 2: Submitting UTR does NOT deduct physical inventory
        self.client.force_authenticate(user=self.customer_a.user)
        sub_res = self.client.post(
            self.submit_utr_url,
            {'order_number': order.order_number, 'utr_number': '436012340001'},
            format='json',
        )
        self.assertEqual(sub_res.status_code, status.HTTP_201_CREATED)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 2)
        self.assertFalse(
            InventoryMovement.objects.filter(
                order=order,
                movement_type=InventoryMovement.MovementType.SALE_DEDUCTION,
            ).exists()
        )

        # Rule 5: Rejecting UTR keeps order active and keeps inventory reserved (does NOT release stock)
        first_sub = order.manual_upi_payments.get()
        reject_manual_upi_payment(
            first_sub,
            admin_user=self.admin_user,
            rejection_reason='UTR mismatch on merchant statement.',
        )
        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.stock_state, Order.StockState.RESERVED)
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 2)
        self.assertFalse(
            InventoryMovement.objects.filter(
                order=order,
                movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
            ).exists()
        )

        # Submit valid UTR & Admin marks Paid -> Rule 3: inventory MUST remain reserved, not deducted
        self.client.post(
            self.submit_utr_url,
            {'order_number': order.order_number, 'utr_number': '436012340002'},
            format='json',
        )
        second_sub = order.manual_upi_payments.first()
        approve_manual_upi_payment(second_sub, admin_user=self.admin_user, review_note='Settled in PhonePe Business.')
        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(order.stock_state, Order.StockState.RESERVED)
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 2)

        # Confirmed & Processing stay reserved; Rule 4 & 7: Shipped deducts exactly once
        transition_order_status(order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)
        transition_order_status(order, Order.OrderStatus.PROCESSING, changed_by=self.admin_user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 2)

        transition_order_status(order, Order.OrderStatus.SHIPPED, changed_by=self.admin_user)
        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.stock_state, Order.StockState.DEDUCTED)
        self.assertEqual(self.inventory.on_hand_stock, 2)
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=order,
                movement_type=InventoryMovement.MovementType.SALE_DEDUCTION,
            ).count(),
            1,
        )

        # Delivering afterwards must not deduct again
        transition_order_status(order, Order.OrderStatus.DELIVERED, changed_by=self.admin_user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 2)

        # Store pickup UPI QR order: Ready for Pickup keeps stock reserved; Picked Up deducts physical stock once
        pickup_res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Pickup Buyer',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                'pickup_time': '15:30',
                'payment_method': 'upi_qr',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(pickup_res.status_code, status.HTTP_201_CREATED, pickup_res.data)
        pickup_order = Order.objects.get(order_number=pickup_res.data['order_number'])
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 2)
        self.assertEqual(self.inventory.reserved_stock, 1)

        self.client.post(
            self.submit_utr_url,
            {'order_number': pickup_order.order_number, 'utr_number': '436012340003'},
            format='json',
        )
        pickup_sub = pickup_order.manual_upi_payments.first()
        approve_manual_upi_payment(pickup_sub, admin_user=self.admin_user)
        transition_order_status(pickup_order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)
        transition_order_status(pickup_order, Order.OrderStatus.PROCESSING, changed_by=self.admin_user)
        transition_order_status(pickup_order, Order.OrderStatus.READY_FOR_PICKUP, changed_by=self.admin_user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 2)
        self.assertEqual(self.inventory.reserved_stock, 1)

        transition_order_status(pickup_order, Order.OrderStatus.PICKED_UP, changed_by=self.admin_user)
        pickup_order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(pickup_order.stock_state, Order.StockState.DEDUCTED)
        self.assertEqual(self.inventory.on_hand_stock, 1)
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=pickup_order,
                movement_type=InventoryMovement.MovementType.SALE_DEDUCTION,
            ).count(),
            1,
        )

    def test_manual_upi_expiry_single_release_and_late_payment_recovery_workflow(self):
        self._create_qr_config()
        expired_data = self._create_upi_order(authenticated_customer=self.customer_a, quantity=2)
        expired_order = Order.objects.get(order_number=expired_data['order_number'])

        pending_review_data = self._create_upi_order(authenticated_customer=self.customer_a, quantity=1)
        pending_review_order = Order.objects.get(order_number=pending_review_data['order_number'])

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 3)

        # Submit UTR on second order before expiry
        self.client.force_authenticate(user=self.customer_a.user)
        self.client.post(
            self.submit_utr_url,
            {'order_number': pending_review_order.order_number, 'utr_number': '436088880001'},
            format='json',
        )

        # Expire both timestamps, then run cleanup command twice
        past_time = timezone.now() - timedelta(minutes=120)
        Order.objects.filter(pk__in=[expired_order.pk, pending_review_order.pk]).update(payment_expires_at=past_time)

        call_command('expire_unpaid_orders')
        call_command('expire_unpaid_orders')  # idempotent: must not release twice!

        expired_order.refresh_from_db()
        pending_review_order.refresh_from_db()
        self.inventory.refresh_from_db()

        # Rule 6 & 7: Unsubmitted UPI order cancelled & released once; pending-verification order NOT auto-expired
        self.assertEqual(expired_order.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(expired_order.stock_state, Order.StockState.RELEASED)
        self.assertEqual(pending_review_order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(pending_review_order.stock_state, Order.StockState.RESERVED)
        self.assertEqual(self.inventory.reserved_stock, 1)
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=expired_order,
                movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
            ).count(),
            1,
        )

        # Rule 8: Late UTR submission against expired/cancelled order creates NEEDS_RECOVERY, returns 410, keeps stock untouched
        late_res = self.client.post(
            self.submit_utr_url,
            {'order_number': expired_order.order_number, 'utr_number': '436088880002'},
            format='json',
        )
        self.assertEqual(late_res.status_code, status.HTTP_410_GONE)
        self.assertEqual(late_res.data['code'], 'order_payment_expired')
        self.assertEqual(late_res.data['manual_upi_payment']['status'], ManualUPIPayment.Status.NEEDS_RECOVERY)

        late_sub = ManualUPIPayment.objects.get(order=expired_order, utr_number='436088880002')
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 1)

        # OrderAdmin workflow guide surfaces late recovery guidance clearly even though order is Cancelled
        order_admin = OrderAdmin(Order, AdminSite())
        guide_html = str(order_admin.order_workflow_guide(expired_order))
        self.assertIn('Late UPI Payment Recovery Needed', guide_html)

        # Late admin verification of pending_review_order past its deadline flags NEEDS_RECOVERY & releases stock once
        pending_sub = pending_review_order.manual_upi_payments.get()
        with self.assertRaises(PaymentExpiredError):
            approve_manual_upi_payment(pending_sub, admin_user=self.admin_user, review_note='Late verification check.')
        pending_review_order.refresh_from_db()
        pending_sub.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(pending_review_order.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(pending_review_order.stock_state, Order.StockState.RELEASED)
        self.assertEqual(pending_sub.status, ManualUPIPayment.Status.NEEDS_RECOVERY)
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(self.inventory.on_hand_stock, 4)

        # Admin cannot resolve as refunded without structured refund evidence
        upi_admin = ManualUPIPaymentAdmin(ManualUPIPayment, AdminSite())
        rf = RequestFactory()
        req = rf.post('/admin/payments/manualupipayment/')
        req.user = self.admin_user
        missing_ev_form = ManualUPIPaymentAdminForm(
            data={
                'verification_decision': 'resolve_recovery_refunded',
                'reconciliation_note': 'Refunded without structured evidence check.',
            },
            instance=late_sub,
        )
        self.assertFalse(missing_ev_form.is_valid())

        # Admin resolves late recovery with structured refund evidence without modifying inventory
        confirmed_ts = timezone.now() - timedelta(minutes=1)
        form = ManualUPIPaymentAdminForm(
            data={
                'verification_decision': 'resolve_recovery_refunded',
                'reconciliation_note': 'Refunded Rs 39,998.00 via PhonePe Business TXN.',
                'refund_reference_input': 'REFUNDR999111',
                'refund_amount_input': '39998.00',
                'refund_confirmed_at_input': confirmed_ts.strftime('%Y-%m-%d %H:%M:%S'),
            },
            instance=late_sub,
        )
        self.assertTrue(form.is_valid(), form.errors)
        with patch('payments.admin.messages.success'):
            upi_admin.save_model(req, late_sub, form, change=True)

        late_sub.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(late_sub.status, ManualUPIPayment.Status.RECOVERY_RESOLVED)
        self.assertEqual(late_sub.refund_reference, 'REFUNDR999111')
        self.assertEqual(late_sub.refund_amount, Decimal('39998.00'))
        self.assertIsNotNone(late_sub.refund_confirmed_at)
        self.assertEqual(self.inventory.on_hand_stock, 4)
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(
            [log.action for log in late_sub.audit_logs.all()],
            ['recovery_flagged', 'recovery_resolved'],
        )
        # Non-staff user cannot call resolve_manual_upi_recovery directly
        with self.assertRaises(PermissionDenied):
            resolve_manual_upi_recovery(
                pending_sub,
                admin_user=self.non_staff_user,
                resolution='refunded',
                review_note='Unauthorized check',
                refund_reference='UNAUTHREF123',
                refund_amount=Decimal('19999.00'),
                refund_confirmed_at=confirmed_ts,
            )


@override_settings(
    EMAIL_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test',
)
class PaymentOutboxLifecycleEmailTests(APITestCase):
    def setUp(self):
        from customers.email_otp import InMemoryEmailOTPProvider
        InMemoryEmailOTPProvider.outbox.clear()
        self.cat = Category.objects.create(name='Phones', slug='phones-pay-email')
        self.product = Product.objects.create(name='Vivo V40', slug='vivo-v40', category=self.cat, is_active=True)
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='VV40-256',
            attributes={'Storage': '256GB'},
            price=Decimal('34999.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant, on_hand_stock=5, reserved_stock=0)
        from django.contrib.auth import get_user_model
        self.admin_user = get_user_model().objects.create_superuser('paymailadmin', 'payadmin@isra.test', 'AdminPass123!')
        self.customer, _ = Customer.get_or_create_for_email('sana@gmail.com')
        self.client.force_authenticate(user=self.customer.user)
        from orders.models import DeliveryZone, ServiceablePinCode

        email_zone = DeliveryZone.objects.create(
            name='Bengaluru Central Zone',
            slug='paymail-blr-zone',
            delivery_charge=Decimal('0.00'),
            is_active=True,
        )
        ServiceablePinCode.objects.create(pin_code='560025', zone=email_zone, is_active=True)
        MerchantUPIQRConfig.objects.create(
            merchant_name='ISRA MOBILES',
            upi_id='isramobiles@okicici',
            qr_image=SimpleUploadedFile('paymail-qr.png', _TEST_PNG_BYTES, content_type='image/png'),
            is_active=True,
        )
        self.order_create_url = reverse('order-create')
        self.submit_utr_url = reverse('payment-upi-qr-submit-utr')

    def test_upi_rejection_and_unpaid_expiry_emit_outbox_emails_without_internal_review_notes(self):
        from customers.email_otp import InMemoryEmailOTPProvider
        from notifications.models import EmailOutbox

        # 1. UPI rejection email to customer excludes admin internal review_note
        with self.captureOnCommitCallbacks(execute=True):
            order_res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Sana Fatima',
                    'customer_mobile': '9876543210',
                    'customer_email': 'sana@gmail.com',
                    'fulfilment_method': 'home_delivery',
                    'payment_method': 'upi_qr',
                    'building_details': '12B',
                    'street_locality': 'Residency Road',
                    'area': 'Central',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pin_code': '560025',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
            self.assertEqual(order_res.status_code, status.HTTP_201_CREATED)
            utr_res = self.client.post(
                self.submit_utr_url,
                {
                    'order_number': order_res.data['order_number'],
                    'utr_number': '510099998888',
                },
                format='json',
            )
            self.assertEqual(utr_res.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=order_res.data['order_number'])
        sub = ManualUPIPayment.objects.get(order=order)
        InMemoryEmailOTPProvider.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            reject_manual_upi_payment(
                sub,
                admin_user=self.admin_user,
                rejection_reason='UTR mismatch on statement.',
                review_note='SECRET_INTERNAL_BANK_AUDIT_NOTE',
            )

        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)
        rej_mail = InMemoryEmailOTPProvider.outbox[0]
        self.assertEqual(rej_mail['to'], 'sana@gmail.com')
        self.assertIn('UTR mismatch on statement.', rej_mail['text'])
        self.assertNotIn('SECRET_INTERNAL_BANK_AUDIT_NOTE', rej_mail['text'])
        self.assertTrue(
            EmailOutbox.objects.filter(
                order=order,
                event_type='upi_payment_rejected',
                status=EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
            ).exists()
        )

        # 2. Unpaid order auto-expiry emits order_expired_cancelled email
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            exp_res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Expired Buyer',
                    'customer_mobile': '9876543211',
                    'customer_email': 'expired@gmail.com',
                    'fulfilment_method': 'home_delivery',
                    'payment_method': 'upi_qr',
                    'building_details': '14A',
                    'street_locality': 'Residency Road',
                    'area': 'Central',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pin_code': '560025',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
        from payments.services import expire_unpaid_order

        exp_order = Order.objects.get(order_number=exp_res.data['order_number'])
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            expire_unpaid_order(exp_order, reason='UPI window elapsed.')

        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)
        exp_mail = InMemoryEmailOTPProvider.outbox[0]
        self.assertEqual(exp_mail['to'], 'expired@gmail.com')
        self.assertIn('Expired & Cancelled', exp_mail['subject'])
        self.assertTrue(
            EmailOutbox.objects.filter(
                order=exp_order,
                event_type='order_expired_cancelled',
                status=EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
            ).exists()
        )


@override_settings(**TEST_RAZORPAY_SETTINGS, EMAIL_DELIVERY_BACKEND='in_memory', SHOP_OWNER_EMAIL='owner@isramobiles.test')
class Phase4GatewayReliabilityTests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='p4-phones')
        self.brand = Brand.objects.create(name='Samsung', slug='p4-samsung')
        self.product = Product.objects.create(
            name='Galaxy Z Fold 6',
            slug='p4-fold-6',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='P4-ZF6-256',
            attributes={'storage': '256GB'},
            price=Decimal('120000.00'),
            is_active=True,
        )
        self.inventory = Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=5,
            reserved_stock=0,
            low_stock_threshold=1,
            is_configured=True,
        )
        self.customer, _ = Customer.get_or_create_for_email('phase4buyer@gmail.com')
        self.admin_user = get_user_model().objects.create_superuser(
            username='p4_admin',
            email='p4admin@isramobiles.test',
            password='AdminPass4Test!',
        )
        self.order_create_url = reverse('order-create')
        self.payment_create_url = reverse('payment-create')
        self.payment_verify_url = reverse('payment-verify')
        self.payment_failure_url = reverse('payment-failure')
        self.webhook_url = reverse('payment-webhook-razorpay')

    def tearDown(self):
        cache.clear()

    def _create_online_order(self):
        self.client.force_authenticate(user=self.customer.user)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Phase Four Buyer',
                'customer_mobile': '9876543210',
                'customer_email': 'phase4buyer@gmail.com',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': tomorrow,
                'pickup_time': '15:00',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return Order.objects.get(order_number=res.data['order_number'])

    def _checkout_sig(self, gw_order_id, gw_payment_id):
        msg = f'{gw_order_id}|{gw_payment_id}'.encode('utf-8')
        return hmac.new(
            TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'].encode('utf-8'),
            msg,
            hashlib.sha256,
        ).hexdigest()

    def _webhook_sig(self, raw_body):
        return hmac.new(
            TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'].encode('utf-8'),
            raw_body,
            hashlib.sha256,
        ).hexdigest()

    def test_create_timeout_marks_unknown_blocks_duplicate_and_cancel_and_http_error_cleans_up(self):
        from io import StringIO
        from payments.gateway import PaymentGatewayTimeoutError
        from payments.models import PaymentAttemptAuditLog

        order = self._create_online_order()

        # 1. Explicit gateway HTTP rejection (non-timeout) cleans up unfilled CREATED reservation so customer can retry
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            side_effect=PaymentGatewayError('Razorpay API rejected currency test.'),
        ):
            fail_init = self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                format='json',
            )
        self.assertEqual(fail_init.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(PaymentAttempt.objects.filter(order=order).count(), 1)
        self.assertEqual(
            PaymentAttempt.objects.get(order=order).status,
            PaymentAttempt.Status.FAILED,
        )

        # 2. Timeout during gateway order creation leaves attempt UNKNOWN + blocks duplicate create, cancel, & expiry
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            side_effect=PaymentGatewayTimeoutError('Gateway socket read timed out.'),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                timeout_res = self.client.post(
                    self.payment_create_url,
                    {'order_number': order.order_number},
                    format='json',
                )
        self.assertEqual(timeout_res.status_code, status.HTTP_504_GATEWAY_TIMEOUT)
        self.assertEqual(timeout_res.data['code'], 'gateway_timeout')
        self.assertTrue(timeout_res.data['outcome_unknown'])

        unknown_attempt = PaymentAttempt.objects.get(
            order=order,
            status=PaymentAttempt.Status.UNKNOWN,
        )
        self.assertIn('timed out', unknown_attempt.unknown_reason.lower())
        self.assertIsNotNone(unknown_attempt.unknown_since)
        self.assertTrue(
            PaymentAttemptAuditLog.objects.filter(
                payment_attempt=unknown_attempt,
                action=PaymentAttemptAuditLog.Action.OUTCOME_UNKNOWN,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                customer=self.customer,
                order=order,
                notification_type=Notification.NotificationType.PAYMENT_OUTCOME_UNKNOWN,
            ).exists()
        )

        # Blind duplicate create is blocked cleanly
        dup_res = self.client.post(
            self.payment_create_url,
            {'order_number': order.order_number},
            format='json',
        )
        self.assertEqual(dup_res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(dup_res.data['code'], 'payment_outcome_unknown')

        # Customer cancellation blocked while gateway outcome is UNKNOWN
        cancel_res = self.client.post(
            reverse('my-orders-cancel', kwargs={'order_number': order.order_number}),
            {},
            format='json',
        )
        self.assertEqual(cancel_res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(cancel_res.data['code'], 'payment_outcome_unknown')

        # Expiry cron skips orders with active UNKNOWN attempt even past deadline
        Order.objects.filter(pk=order.pk).update(
            payment_expires_at=timezone.now() - timedelta(minutes=20)
        )
        out = StringIO()
        call_command('expire_unpaid_orders', limit=50, stdout=out)
        self.assertIn('Expired and released stock for 0', out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.stock_state, Order.StockState.RESERVED)

    def test_verify_timeout_unknown_and_admin_reconciliation_transitions_and_monotonic_capture(self):
        from payments.admin import reconcile_selected_unknown_attempts
        from payments.gateway import PaymentGatewayTimeoutError
        from payments.services import (
            reconcile_unknown_payment_attempt,
            validate_payment_attempt_transition,
        )

        # Case 1: Timeout during verification -> UNKNOWN -> Admin action recovers captured payment -> PAID
        order1 = self._create_online_order()
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_VerTimeout1', 'amount': int(order1.total * 100), 'currency': 'INR'},
        ):
            self.assertEqual(
                self.client.post(self.payment_create_url, {'order_number': order1.order_number}, format='json').status_code,
                status.HTTP_201_CREATED,
            )

        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            side_effect=PaymentGatewayTimeoutError('Verification socket timed out.'),
        ):
            v_timeout = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order1.order_number,
                    'razorpay_order_id': 'order_VerTimeout1',
                    'razorpay_payment_id': 'pay_VerTimeout1',
                    'razorpay_signature': self._checkout_sig('order_VerTimeout1', 'pay_VerTimeout1'),
                },
                format='json',
            )
        self.assertEqual(v_timeout.status_code, status.HTTP_504_GATEWAY_TIMEOUT)
        self.assertEqual(v_timeout.data['code'], 'gateway_timeout')
        attempt1 = PaymentAttempt.objects.get(order=order1)
        self.assertEqual(attempt1.status, PaymentAttempt.Status.UNKNOWN)

        # Reconcile via admin action with fetch_payment returning captured payment
        from django.contrib.messages.storage.fallback import FallbackStorage

        attempt_admin = PaymentAttemptAdmin(PaymentAttempt, AdminSite())
        rf = RequestFactory()
        req = rf.post('/admin/payments/paymentattempt/')
        req.user = self.admin_user
        setattr(req, 'session', 'session')
        req._messages = FallbackStorage(req)
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_VerTimeout1',
                'order_id': 'order_VerTimeout1',
                'amount': int(order1.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            reconcile_selected_unknown_attempts(
                attempt_admin,
                req,
                PaymentAttempt.objects.filter(pk=attempt1.pk),
            )

        order1.refresh_from_db()
        attempt1.refresh_from_db()
        self.assertEqual(attempt1.status, PaymentAttempt.Status.CAPTURED)
        self.assertEqual(order1.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(order1.order_status, Order.OrderStatus.PENDING)

        # Monotonic guard: CAPTURED cannot be downgraded to FAILED, AUTHORIZED, or UNKNOWN via failure callback, webhook, or validator
        with self.assertRaises(PaymentStateError):
            validate_payment_attempt_transition(
                PaymentAttempt.Status.CAPTURED,
                PaymentAttempt.Status.FAILED,
            )

        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_VerTimeout1',
                'order_id': 'order_VerTimeout1',
                'amount': int(order1.total * 100),
                'currency': 'INR',
                'status': 'failed',
            },
        ):
            fail_cb = self.client.post(
                self.payment_failure_url,
                {
                    'order_number': order1.order_number,
                    'razorpay_order_id': 'order_VerTimeout1',
                    'razorpay_payment_id': 'pay_VerTimeout1',
                    'error_code': 'GATEWAY_ERROR',
                },
                format='json',
            )
            self.assertEqual(fail_cb.status_code, status.HTTP_200_OK)

        fail_wh_body = json.dumps({
            'event': 'payment.failed',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_VerTimeout1',
                        'order_id': 'order_VerTimeout1',
                        'amount': int(order1.total * 100),
                        'currency': 'INR',
                        'status': 'failed',
                        'error_code': 'BAD_REQUEST',
                    }
                }
            },
        }).encode('utf-8')
        self.client.force_authenticate(user=None)
        wh_down = self.client.post(
            self.webhook_url,
            data=fail_wh_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=self._webhook_sig(fail_wh_body),
            HTTP_X_RAZORPAY_EVENT_ID='evt_no_downgrade_1',
        )
        self.assertEqual(wh_down.status_code, status.HTTP_200_OK)
        attempt1.refresh_from_db()
        order1.refresh_from_db()
        self.assertEqual(attempt1.status, PaymentAttempt.Status.CAPTURED)
        self.assertEqual(order1.payment_status, Order.PaymentStatus.PAID)

        # Case 2a: Reconcile UNKNOWN when create timed out before gateway_order_id was captured -> no_gateway_identifiers (remains UNKNOWN safely)
        order2 = self._create_online_order()
        attempt2 = PaymentAttempt.objects.create(
            order=order2,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            amount=order2.total,
            amount_paise=int(order2.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.UNKNOWN,
            unknown_reason='create timeout',
            unknown_since=timezone.now(),
        )
        reconciled_att, _, outcome = reconcile_unknown_payment_attempt(attempt2, admin_user=self.admin_user)
        self.assertEqual(outcome, 'no_gateway_identifiers')
        self.assertEqual(reconciled_att.status, PaymentAttempt.Status.UNKNOWN)

        # Case 2b: Reconcile UNKNOWN with gateway_order_id via fetch_order_payments -> FAILED cleanly
        order2b = self._create_online_order()
        attempt2b = PaymentAttempt.objects.create(
            order=order2b,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            gateway_order_id='order_CreateTimedOutWithId2',
            amount=order2b.total,
            amount_paise=int(order2b.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.UNKNOWN,
            unknown_reason='verify timeout before payment id stored',
            unknown_since=timezone.now(),
        )
        with patch.object(
            RazorpayGateway,
            'fetch_order_payments',
            return_value={
                'items': [
                    {
                        'id': 'pay_Fail2b',
                        'order_id': 'order_CreateTimedOutWithId2',
                        'amount': int(order2b.total * 100),
                        'currency': 'INR',
                        'status': 'failed',
                        'error_description': 'Card declined by issuer',
                    }
                ]
            },
        ):
            rec_att2b, _, outcome2b = reconcile_unknown_payment_attempt(attempt2b, admin_user=self.admin_user)
        self.assertEqual(outcome2b, 'failed')
        self.assertEqual(rec_att2b.status, PaymentAttempt.Status.FAILED)

        # Case 3: Reconcile UNKNOWN after order cancelled while gateway captured -> NEEDS_RECOVERY (never reactivates)
        order3 = self._create_online_order()
        attempt3 = PaymentAttempt.objects.create(
            order=order3,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            gateway_order_id='order_UnkCancelled3',
            gateway_payment_id='pay_UnkCancelled3',
            amount=order3.total,
            amount_paise=int(order3.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.UNKNOWN,
            unknown_reason='verify timeout',
            unknown_since=timezone.now(),
        )
        Order.objects.filter(pk=order3.pk).update(
            order_status=Order.OrderStatus.CANCELLED,
            stock_state=Order.StockState.RELEASED,
        )
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_UnkCancelled3',
                'order_id': 'order_UnkCancelled3',
                'amount': int(order3.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            rec_att3, rec_ord3, outcome3 = reconcile_unknown_payment_attempt(attempt3, admin_user=self.admin_user)
        self.assertEqual(outcome3, 'needs_recovery')
        self.assertEqual(rec_att3.status, PaymentAttempt.Status.NEEDS_RECOVERY)
        self.assertEqual(rec_ord3.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(rec_ord3.stock_state, Order.StockState.RELEASED)

    def test_webhook_preserves_failed_events_and_handles_retry_and_authorized(self):
        order = self._create_online_order()
        attempt = PaymentAttempt.objects.create(
            order=order,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            gateway_order_id='order_WhPreserve1',
            amount=order.total,
            amount_paise=int(order.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.CREATED,
        )

        # 1. Transient unexpected DB error inside Tx 2 preserves WebhookEvent row with FAILED status & attempt_count
        cap_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_WhPreserve1',
                        'order_id': 'order_WhPreserve1',
                        'amount': int(order.total * 100),
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        self.client.force_authenticate(user=None)
        with patch('payments.services._mark_payment_captured', side_effect=RuntimeError('Simulated transient glitch')):
            res_err = self.client.post(
                self.webhook_url,
                data=cap_body,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=self._webhook_sig(cap_body),
                HTTP_X_RAZORPAY_EVENT_ID='evt_fail_preserve_1',
            )
        self.assertEqual(res_err.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        ev = WebhookEvent.objects.get(event_id='evt_fail_preserve_1')
        self.assertEqual(ev.processing_status, WebhookEvent.ProcessingStatus.FAILED)
        self.assertEqual(ev.attempt_count, 1)
        self.assertEqual(ev.gateway_payment_id, 'pay_WhPreserve1')
        self.assertEqual(ev.payload_summary.get('id'), 'pay_WhPreserve1')

        # Retry exact same webhook event succeeds and upgrades PROCESSED
        res_retry = self.client.post(
            self.webhook_url,
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=self._webhook_sig(cap_body),
            HTTP_X_RAZORPAY_EVENT_ID='evt_fail_preserve_1',
        )
        self.assertEqual(res_retry.status_code, status.HTTP_200_OK)
        ev.refresh_from_db()
        attempt.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(ev.processing_status, WebhookEvent.ProcessingStatus.PROCESSED)
        self.assertEqual(ev.attempt_count, 2)
        self.assertEqual(attempt.status, PaymentAttempt.Status.CAPTURED)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)

    def test_strict_refund_evidence_validation_and_audit_preservation(self):
        from django.forms.models import model_to_dict
        from payments.models import PaymentAttemptAuditLog
        from payments.services import resolve_order_reconciliation

        order = self._create_online_order()
        Order.objects.filter(pk=order.pk).update(
            order_status=Order.OrderStatus.CANCELLED,
            stock_state=Order.StockState.RELEASED,
        )
        order.refresh_from_db()
        attempt = PaymentAttempt.objects.create(
            order=order,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            gateway_order_id='order_RefundStrict1',
            gateway_payment_id='pay_RefundStrict1',
            amount=order.total,
            amount_paise=int(order.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.NEEDS_RECOVERY,
            recovery_note='Captured after cancellation.',
        )

        # Reject missing / malformed Razorpay rfnd_ ID / reusing pay_ / excessive amount / future timestamp
        valid_ts = timezone.now() - timedelta(minutes=2)
        bad_cases = [
            dict(refund_reference='', refund_amount=order.total, refund_confirmed_at=valid_ts),
            dict(refund_reference='BADREFUND123', refund_amount=order.total, refund_confirmed_at=valid_ts),
            dict(refund_reference='pay_RefundStrict1', refund_amount=order.total, refund_confirmed_at=valid_ts),
            dict(refund_reference='rfnd_Ok12345', refund_amount=Decimal('0.00'), refund_confirmed_at=valid_ts),
            dict(refund_reference='rfnd_Ok12345', refund_amount=order.total + Decimal('1.00'), refund_confirmed_at=valid_ts),
            dict(refund_reference='rfnd_Ok12345', refund_amount=order.total, refund_confirmed_at=None),
            dict(refund_reference='rfnd_Ok12345', refund_amount=order.total, refund_confirmed_at=timezone.now() + timedelta(hours=1)),
        ]
        for bad_kwargs in bad_cases:
            with self.assertRaises(ValidationError, msg=f'Should reject {bad_kwargs}'):
                resolve_order_reconciliation(
                    order,
                    admin_user=self.admin_user,
                    resolution='refunded',
                    review_note='Validating refund evidence.',
                    **bad_kwargs,
                )

        # Valid Razorpay refund evidence resolves cleanly without touching CANCELLED order or RELEASED stock
        base_form_data = {
            k: ('' if v is None else v)
            for k, v in model_to_dict(order, fields=OrderAdminForm.Meta.fields).items()
        }
        good_form = OrderAdminForm(
            data={
                **base_form_data,
                'reconciliation_decision': 'refunded',
                'reconciliation_note': 'Verified Razorpay full refund settlement.',
                'refund_reference': 'rfnd_Phase4Valid99',
                'refund_amount': str(order.total),
                'refund_confirmed_at': valid_ts.strftime('%Y-%m-%d %H:%M:%S'),
            },
            instance=order,
        )
        self.assertTrue(good_form.is_valid(), good_form.errors)

        count, updated_order = resolve_order_reconciliation(
            order,
            admin_user=self.admin_user,
            resolution='refunded',
            review_note='Verified Razorpay full refund settlement.',
            refund_reference='rfnd_Phase4Valid99',
            refund_amount=order.total,
            refund_confirmed_at=valid_ts,
        )
        self.assertEqual(count, 1)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.RECOVERY_RESOLVED)
        self.assertEqual(attempt.refund_reference, 'rfnd_Phase4Valid99')
        self.assertEqual(attempt.refund_amount, order.total)
        self.assertEqual(updated_order.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(updated_order.payment_status, Order.PaymentStatus.REFUNDED)
        self.assertEqual(updated_order.stock_state, Order.StockState.RELEASED)

        audit = PaymentAttemptAuditLog.objects.get(
            payment_attempt=attempt,
            action=PaymentAttemptAuditLog.Action.RECOVERY_RESOLVED,
        )
        self.assertEqual(audit.refund_reference, 'rfnd_Phase4Valid99')
        self.assertEqual(audit.refund_amount, order.total)


@override_settings(**TEST_RAZORPAY_SETTINGS, EMAIL_DELIVERY_BACKEND='in_memory', SHOP_OWNER_EMAIL='owner@isramobiles.test')
class Phase4ConcurrencyPostgreSQLTests(APITransactionTestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Smartphones', slug='p4-conc-phones')
        self.brand = Brand.objects.create(name='Apple', slug='p4-conc-apple')
        self.product = Product.objects.create(
            name='iPhone 16 Plus',
            slug='p4-conc-iphone16plus',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='P4CONC-128',
            attributes={'storage': '128GB'},
            price=Decimal('89999.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant, on_hand_stock=6, reserved_stock=0, is_configured=True)
        self.customer, _ = Customer.get_or_create_for_email('p4concbuyer@gmail.com')
        self.order_create_url = reverse('order-create')
        self.payment_create_url = reverse('payment-create')
        self.payment_verify_url = reverse('payment-verify')
        self.webhook_url = reverse('payment-webhook-razorpay')

    def tearDown(self):
        cache.clear()

    def _make_order(self, idem):
        from rest_framework.test import APIClient

        c = APIClient()
        c.force_authenticate(user=self.customer.user)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        r = c.post(
            self.order_create_url,
            {
                'customer_name': 'Conc Phase 4',
                'customer_mobile': '9876543210',
                'customer_email': 'p4concbuyer@gmail.com',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'pickup_date': tomorrow,
                'pickup_time': '14:00',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=idem,
        )
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        return Order.objects.get(order_number=r.data['order_number'])

    def test_concurrent_payment_create_produces_one_gateway_order_and_one_attempt(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from django.db import close_old_connections, connections
        from rest_framework.test import APIClient

        order = self._make_order('p4-conc-create-1')
        gateway_calls = []
        gateway_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def _slow_gateway_create(*, amount_paise, currency, receipt, notes=None):
            with gateway_lock:
                gateway_calls.append(receipt)
            time.sleep(0.15)
            return {'id': 'order_ConcCreateSingle1', 'amount': amount_paise, 'currency': currency}

        def _worker(_idx):
            close_old_connections()
            try:
                c = APIClient()
                c.force_authenticate(user=self.customer.user)
                barrier.wait(timeout=5)
                resp = c.post(
                    self.payment_create_url,
                    {'order_number': order.order_number},
                    format='json',
                )
                return resp.status_code, resp.data
            finally:
                connections.close_all()

        with patch.object(RazorpayGateway, 'create_gateway_order', side_effect=_slow_gateway_create):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(_worker, range(2)))

        statuses = sorted(code for code, _ in results)
        # Expect one 201 CREATED and the sibling hitting 409 lease-in-progress (or replaying 200 CREATED once completed)
        self.assertIn(status.HTTP_201_CREATED, statuses)
        self.assertTrue(
            all(code in (status.HTTP_200_OK, status.HTTP_201_CREATED, status.HTTP_409_CONFLICT) for code in statuses),
            results,
        )
        self.assertEqual(len(gateway_calls), 1)
        self.assertEqual(PaymentAttempt.objects.filter(order=order, gateway_order_id='order_ConcCreateSingle1').count(), 1)

    def test_concurrent_verify_and_webhook_capture_capture_strictly_once(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from django.db import close_old_connections, connections
        from notifications.models import EmailOutbox
        from rest_framework.test import APIClient

        order = self._make_order('p4-conc-vw-1')
        PaymentAttempt.objects.create(
            order=order,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            gateway_order_id='order_ConcVW1',
            amount=order.total,
            amount_paise=int(order.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.CREATED,
        )
        sig = hmac.new(
            TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'].encode('utf-8'),
            b'order_ConcVW1|pay_ConcVW1',
            hashlib.sha256,
        ).hexdigest()
        wh_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_ConcVW1',
                        'order_id': 'order_ConcVW1',
                        'amount': int(order.total * 100),
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        wh_sig = hmac.new(
            TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'].encode('utf-8'),
            wh_body,
            hashlib.sha256,
        ).hexdigest()
        barrier = threading.Barrier(2)

        def _verify_worker():
            close_old_connections()
            try:
                c = APIClient()
                c.force_authenticate(user=self.customer.user)
                barrier.wait(timeout=5)
                return c.post(
                    self.payment_verify_url,
                    {
                        'order_number': order.order_number,
                        'razorpay_order_id': 'order_ConcVW1',
                        'razorpay_payment_id': 'pay_ConcVW1',
                        'razorpay_signature': sig,
                    },
                    format='json',
                ).status_code
            finally:
                connections.close_all()

        def _wh_worker():
            close_old_connections()
            try:
                c = APIClient()
                barrier.wait(timeout=5)
                return c.post(
                    self.webhook_url,
                    data=wh_body,
                    content_type='application/json',
                    HTTP_X_RAZORPAY_SIGNATURE=wh_sig,
                    HTTP_X_RAZORPAY_EVENT_ID='evt_conc_vw_1',
                ).status_code
            finally:
                connections.close_all()

        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_ConcVW1',
                'order_id': 'order_ConcVW1',
                'amount': int(order.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_verify_worker)
                f2 = pool.submit(_wh_worker)
                s1 = f1.result(timeout=15)
                s2 = f2.result(timeout=15)

        self.assertEqual(s1, status.HTTP_200_OK)
        self.assertEqual(s2, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.stock_state, Order.StockState.RESERVED)
        self.assertEqual(EmailOutbox.objects.filter(order=order, event_type='payment_captured').count(), 2)  # customer + owner once

    def test_two_phase_create_and_verify_execute_http_calls_strictly_outside_db_transactions(self):
        from django.db import connection
        from payments.models import PaymentAttemptAuditLog

        order = self._make_order('p4-boundary-1')
        self.client.force_authenticate(user=self.customer.user)
        observed_create_tx = []
        observed_verify_tx = []
        observed_locks = []

        def _fake_create_order(*, amount_paise, currency, receipt, notes=None):
            observed_create_tx.append(connection.in_atomic_block)
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT count(*)
                    FROM pg_locks l
                    JOIN pg_class c ON c.oid = l.relation
                    WHERE l.pid = pg_backend_pid()
                      AND l.mode IN ('RowExclusiveLock', 'ShareRowExclusiveLock', 'ExclusiveLock', 'AccessExclusiveLock')
                      AND c.relname IN ('orders_order', 'payments_paymentattempt', 'inventory_inventory')
                    """
                )
                observed_locks.append(cursor.fetchone()[0])
            return {'id': 'order_Phase4Boundary', 'amount': amount_paise, 'currency': currency}

        with patch.object(RazorpayGateway, 'create_gateway_order', side_effect=_fake_create_order):
            create_res = self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                format='json',
            )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(observed_create_tx, [False])
        self.assertEqual(observed_locks, [0])

        attempt = PaymentAttempt.objects.get(order=order, gateway_order_id='order_Phase4Boundary')
        self.assertFalse(attempt.operation_token)
        self.assertTrue(
            PaymentAttemptAuditLog.objects.filter(
                payment_attempt=attempt,
                action=PaymentAttemptAuditLog.Action.GATEWAY_ORDER_CREATED,
            ).exists()
        )

        def _fake_fetch_payment(payment_id):
            observed_verify_tx.append(connection.in_atomic_block)
            return {
                'id': payment_id,
                'order_id': 'order_Phase4Boundary',
                'amount': int(order.total * 100),
                'currency': 'INR',
                'status': 'captured',
                'method': 'upi',
                'secret_token_should_strip': 'sensitive',
            }

        sig = hmac.new(
            TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'].encode('utf-8'),
            b'order_Phase4Boundary|pay_Phase4Boundary',
            hashlib.sha256,
        ).hexdigest()
        with patch.object(RazorpayGateway, 'fetch_payment', side_effect=_fake_fetch_payment):
            verify_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order.order_number,
                    'razorpay_order_id': 'order_Phase4Boundary',
                    'razorpay_payment_id': 'pay_Phase4Boundary',
                    'razorpay_signature': sig,
                },
                format='json',
            )
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_res.data['captured'])
        self.assertEqual(observed_verify_tx, [False])

        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.CAPTURED)
        self.assertFalse(attempt.verification_token)
        self.assertEqual(attempt.provider_response_metadata.get('method'), 'upi')
        self.assertNotIn('secret_token_should_strip', attempt.provider_response_metadata)

    def test_concurrent_expiry_vs_late_capture_preserves_consistent_invariant(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from django.db import close_old_connections, connections
        from payments.services import expire_unpaid_order_with_outcome
        from rest_framework.test import APIClient

        order = self._make_order('p4-conc-exp-1')
        attempt = PaymentAttempt.objects.create(
            order=order,
            gateway=PaymentAttempt.Gateway.RAZORPAY,
            gateway_order_id='order_ConcExpCap1',
            amount=order.total,
            amount_paise=int(order.total * 100),
            currency='INR',
            status=PaymentAttempt.Status.CREATED,
        )
        Order.objects.filter(pk=order.pk).update(
            payment_expires_at=timezone.now() - timedelta(minutes=10)
        )
        sig = hmac.new(
            TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'].encode('utf-8'),
            b'order_ConcExpCap1|pay_ConcExpCap1',
            hashlib.sha256,
        ).hexdigest()
        barrier = threading.Barrier(2)

        def _exp_worker():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return expire_unpaid_order_with_outcome(order.id, require_past_deadline=True)
            finally:
                connections.close_all()

        def _cap_worker():
            close_old_connections()
            try:
                c = APIClient()
                c.force_authenticate(user=self.customer.user)
                barrier.wait(timeout=5)
                return c.post(
                    self.payment_verify_url,
                    {
                        'order_number': order.order_number,
                        'razorpay_order_id': 'order_ConcExpCap1',
                        'razorpay_payment_id': 'pay_ConcExpCap1',
                        'razorpay_signature': sig,
                    },
                    format='json',
                ).status_code
            finally:
                connections.close_all()

        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_ConcExpCap1',
                'order_id': 'order_ConcExpCap1',
                'amount': int(order.total * 100),
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_exp = pool.submit(_exp_worker)
                f_cap = pool.submit(_cap_worker)
                exp_outcome = f_exp.result(timeout=15)
                cap_code = f_cap.result(timeout=15)

        order.refresh_from_db()
        attempt.refresh_from_db()
        inv = Inventory.objects.get(variant=self.variant)

        if exp_outcome == 'expired':
            # Expiry won first -> verify returned 410, order stayed CANCELLED, stock RELEASED, attempt NEEDS_RECOVERY
            self.assertEqual(cap_code, status.HTTP_410_GONE)
            self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)
            self.assertEqual(order.stock_state, Order.StockState.RELEASED)
            self.assertEqual(attempt.status, PaymentAttempt.Status.NEEDS_RECOVERY)
            self.assertEqual(inv.reserved_stock, 0)
        else:
            # Capture won first -> order stays PENDING while PAID, stock stays RESERVED
            self.assertEqual(cap_code, status.HTTP_200_OK)
            self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
            self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
            self.assertEqual(order.stock_state, Order.StockState.RESERVED)
            self.assertEqual(attempt.status, PaymentAttempt.Status.CAPTURED)
            self.assertEqual(inv.reserved_stock, 1)

