import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from catalogue.models import Category, Product, ProductVariant
from customers.models import Customer
from inventory.models import Inventory
from orders.lifecycle import transition_order_status
from orders.models import Order
from payments.gateway import RazorpayGateway
from .models import Notification
from .services import dispatch_customer_notification

TEST_RAZORPAY_SETTINGS = {
    'RAZORPAY_ENABLED': True,
    'RAZORPAY_KEY_ID': 'rzp_test_notif123',
    'RAZORPAY_KEY_SECRET': 'notif_test_secret_only',
    'RAZORPAY_WEBHOOK_SECRET': 'notif_webhook_secret_only',
    'RAZORPAY_TEST_MODE_ONLY': True,
}


def compute_checkout_signature(gw_order_id, gw_payment_id, secret):
    msg = f'{gw_order_id}|{gw_payment_id}'.encode('utf-8')
    return hmac.new(secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()


def compute_webhook_signature(raw_body_bytes, secret):
    return hmac.new(secret.encode('utf-8'), raw_body_bytes, hashlib.sha256).hexdigest()


@override_settings(**TEST_RAZORPAY_SETTINGS)
class CustomerNotificationTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.product = Product.objects.create(
            name='Samsung Galaxy S23',
            slug='samsung-galaxy-s23',
            category=self.category,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S23-128-BLK',
            price=Decimal('25000.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='notif_admin',
            email='notifadmin@example.com',
            password='unused_test_password_123',
        )

        self.list_url = reverse('notification-list')
        self.unread_count_url = reverse('notification-unread-count')
        self.read_all_url = reverse('notification-mark-all-read')

    def _create_order(self, customer=None, fulfilment='home_delivery', payment_method='pay_on_delivery'):
        order = Order(
            customer=customer,
            customer_name='Customer Test',
            customer_mobile=customer.mobile_number if customer else '9988776655',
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
        if customer is None:
            order.set_guest_access_token()
        order.save()
        return order

    def test_order_lifecycle_notifications_created_for_delivery_and_pickup_excluding_internal_notes(self):
        delivery_order = self._create_order(
            customer=self.customer_a,
            fulfilment=Order.FulfilmentMethod.HOME_DELIVERY,
        )
        transition_order_status(
            delivery_order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
            note='INTERNAL: IMEI check passed at desk.',
            is_customer_visible=False,
        )
        transition_order_status(
            delivery_order,
            Order.OrderStatus.PROCESSING,
            changed_by=self.admin_user,
            note='Packed with protective wrap.',
            is_customer_visible=True,
        )
        transition_order_status(delivery_order, Order.OrderStatus.SHIPPED, changed_by=self.admin_user)
        transition_order_status(delivery_order, Order.OrderStatus.DELIVERED, changed_by=self.admin_user)

        pickup_order = self._create_order(
            customer=self.customer_a,
            fulfilment=Order.FulfilmentMethod.STORE_PICKUP,
        )
        for next_st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
            Order.OrderStatus.PICKED_UP,
        ):
            transition_order_status(pickup_order, next_st, changed_by=self.admin_user)

        cancel_order = self._create_order(
            customer=self.customer_a,
            fulfilment=Order.FulfilmentMethod.STORE_PICKUP,
        )
        transition_order_status(
            cancel_order,
            Order.OrderStatus.CANCELLED,
            changed_by=self.admin_user,
            note='Cancelled upon customer request.',
            is_customer_visible=True,
        )

        notifs = list(Notification.objects.filter(customer=self.customer_a))
        types = {n.notification_type for n in notifs}
        self.assertEqual(
            types,
            {
                Notification.NotificationType.ORDER_CONFIRMED,
                Notification.NotificationType.ORDER_PROCESSING,
                Notification.NotificationType.ORDER_SHIPPED,
                Notification.NotificationType.ORDER_DELIVERED,
                Notification.NotificationType.ORDER_READY_FOR_PICKUP,
                Notification.NotificationType.ORDER_PICKED_UP,
                Notification.NotificationType.ORDER_CANCELLED,
            },
        )
        self.assertEqual(Notification.objects.filter(customer=self.customer_b).count(), 0)

        # Internal admin notes must NEVER appear in customer notifications
        for n in notifs:
            self.assertNotIn('INTERNAL', n.message)
            self.assertNotIn('IMEI', n.message)

        # Customer-visible note IS preserved on the matching notification
        proc_notif = Notification.objects.get(
            order=delivery_order,
            notification_type=Notification.NotificationType.ORDER_PROCESSING,
        )
        self.assertIn('Packed with protective wrap.', proc_notif.message)

    def test_guest_orders_and_inactive_customers_never_generate_notifications(self):
        guest_order = self._create_order(
            customer=None,
            fulfilment=Order.FulfilmentMethod.HOME_DELIVERY,
        )
        for next_st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
            Order.OrderStatus.DELIVERED,
        ):
            transition_order_status(guest_order, next_st, changed_by=self.admin_user)

        self.assertEqual(Notification.objects.count(), 0)

        # Inactive customer should not receive notifications
        self.customer_b.is_active = False
        self.customer_b.save(update_fields=['is_active'])
        inactive_order = self._create_order(
            customer=self.customer_b,
            fulfilment=Order.FulfilmentMethod.STORE_PICKUP,
        )
        transition_order_status(
            inactive_order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
        )
        self.assertEqual(Notification.objects.count(), 0)

    def test_payment_capture_and_failure_notifications_deduplicate_retries_and_hide_payment_secrets(self):
        self.client.force_authenticate(user=self.customer_a.user)
        order_res = self.client.post(
            reverse('order-create'),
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
        self.assertEqual(order_res.status_code, status.HTTP_201_CREATED)
        order_number = order_res.data['order_number']

        # 1. Create attempt #1 -> payment.failed webhook retried twice -> single failure notification
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_Notif1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                reverse('payment-create'),
                {'order_number': order_number},
                format='json',
            )

        fail_body = json.dumps({
            'event': 'payment.failed',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_SecretFail01',
                        'order_id': 'order_Notif1',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'failed',
                        'error_code': 'BAD_REQUEST_ERROR',
                        'error_description': 'Insufficient balance',
                    }
                }
            },
        }).encode('utf-8')
        fail_sig = compute_webhook_signature(fail_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])

        for _ in range(2):
            wh_res = self.client.post(
                reverse('payment-webhook-razorpay'),
                data=fail_body,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=fail_sig,
                HTTP_X_RAZORPAY_EVENT_ID='evt_notif_fail_1',
            )
            self.assertEqual(wh_res.status_code, 200)

        failed_notifs = Notification.objects.filter(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.PAYMENT_FAILED,
        )
        self.assertEqual(failed_notifs.count(), 1)
        self.assertNotIn('pay_SecretFail01', failed_notifs[0].message)
        self.assertNotIn('order_Notif1', failed_notifs[0].message)

        # 2. Retry payment -> capture verify + webhook retry -> single captured notification
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_Notif2', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                reverse('payment-create'),
                {'order_number': order_number},
                format='json',
            )

        verify_sig = compute_checkout_signature(
            'order_Notif2', 'pay_SecretOk02', TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET']
        )
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_SecretOk02',
                'order_id': 'order_Notif2',
                'amount': 2500000,
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            for _ in range(2):
                ver = self.client.post(
                    reverse('payment-verify'),
                    {
                        'order_number': order_number,
                        'razorpay_order_id': 'order_Notif2',
                        'razorpay_payment_id': 'pay_SecretOk02',
                        'razorpay_signature': verify_sig,
                    },
                    format='json',
                )
                self.assertEqual(ver.status_code, status.HTTP_200_OK)

        # Follow up with webhook capture for same order -> no duplicate captured notification
        cap_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_SecretOk02',
                        'order_id': 'order_Notif2',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        cap_sig = compute_webhook_signature(cap_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        self.client.post(
            reverse('payment-webhook-razorpay'),
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=cap_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_notif_cap_2',
        )

        cap_notifs = Notification.objects.filter(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.PAYMENT_CAPTURED,
        )
        self.assertEqual(cap_notifs.count(), 1)
        self.assertNotIn('pay_SecretOk02', cap_notifs[0].message)
        self.assertNotIn('order_Notif2', cap_notifs[0].message)

    def test_duplicate_event_key_idempotency(self):
        first = dispatch_customer_notification(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.ORDER_CONFIRMED,
            title='Order updated',
            message='Order confirmed.',
            event_key='unique-event-key-123',
        )
        second = dispatch_customer_notification(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.ORDER_CONFIRMED,
            title='Order updated',
            message='Order confirmed.',
            event_key='unique-event-key-123',
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 0)
        self.assertEqual(Notification.objects.filter(event_key='unique-event-key-123').count(), 1)

    def test_api_auth_ownership_read_unread_mark_all_and_pagination(self):
        # 1. Unauthenticated requests blocked with 401
        self.client.force_authenticate(user=None)
        for endpoint in (self.list_url, self.unread_count_url):
            self.assertEqual(self.client.get(endpoint).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.post(self.read_all_url).status_code, status.HTTP_401_UNAUTHORIZED)

        # Create 12 notifications for customer A and 1 for customer B
        order_a = self._create_order(customer=self.customer_a)
        order_b = self._create_order(customer=self.customer_b)

        for idx in range(12):
            dispatch_customer_notification(
                customer=self.customer_a,
                notification_type=Notification.NotificationType.ORDER_PROCESSING,
                title=f'Update #{idx + 1}',
                message=f'Update body {idx + 1}',
                order=order_a,
                event_key=f'pag-test-{idx}',
            )
        notif_b = dispatch_customer_notification(
            customer=self.customer_b,
            notification_type=Notification.NotificationType.ORDER_CONFIRMED,
            title='Customer B Only',
            message='Private to B',
            order=order_b,
            event_key='priv-b-1',
        )[0]

        self.client.force_authenticate(user=self.customer_a.user)

        # Unread count & paginated list
        cnt_res = self.client.get(self.unread_count_url)
        self.assertEqual(cnt_res.status_code, status.HTTP_200_OK)
        self.assertEqual(cnt_res.data['unread_count'], 12)

        page1 = self.client.get(f'{self.list_url}?page=1&page_size=5')
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(page1.data['count'], 12)
        self.assertEqual(page1.data['total_pages'], 3)
        self.assertEqual(len(page1.data['results']), 5)
        self.assertEqual(page1.data['results'][0]['order_number'], order_a.order_number)
        self.assertEqual(
            page1.data['results'][0]['order_url'],
            f'/my-orders/{order_a.order_number}/',
        )

        # Customer A cannot see or mark Customer B's notification as read
        other_read = self.client.post(
            reverse('notification-mark-read', kwargs={'notification_id': notif_b.id})
        )
        self.assertEqual(other_read.status_code, status.HTTP_404_NOT_FOUND)
        notif_b.refresh_from_db()
        self.assertFalse(notif_b.is_read)

        # Customer A marks one notification as read
        target_id = page1.data['results'][0]['id']
        mark_one = self.client.post(
            reverse('notification-mark-read', kwargs={'notification_id': target_id})
        )
        self.assertEqual(mark_one.status_code, status.HTTP_200_OK)
        self.assertTrue(mark_one.data['notification']['is_read'])
        self.assertIsNotNone(mark_one.data['notification']['read_at'])
        self.assertEqual(mark_one.data['unread_count'], 11)

        # Customer A marks all notifications read without affecting Customer B
        mark_all = self.client.post(self.read_all_url)
        self.assertEqual(mark_all.status_code, status.HTTP_200_OK)
        self.assertEqual(mark_all.data['marked_read'], 11)
        self.assertEqual(mark_all.data['unread_count'], 0)
        notif_b.refresh_from_db()
        self.assertFalse(notif_b.is_read)


@override_settings(
    EMAIL_DELIVERY_BACKEND='brevo',
    BREVO_API_KEY='xkeysib-top-secret-test-key-999',
    BREVO_SENDER_EMAIL='no-reply@isramobiles.in',
    BREVO_SENDER_NAME='ISRA MOBILES\r\nBcc:evil@example.com',
    BREVO_REPLY_TO_EMAIL='support@isramobiles.in',
    BREVO_API_TIMEOUT_SECONDS=5,
)
class BrevoProviderAndOutboxTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Devices', slug='devices-brevo-test')
        self.product = Product.objects.create(
            name='Pixel 9',
            slug='pixel-9',
            category=self.category,
            is_active=True,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='PX9-128',
            attributes={'Color': 'Obsidian'},
            price=Decimal('69999.00'),
            is_active=True,
        )
        Inventory.objects.create(variant=self.variant, on_hand_stock=10, reserved_stock=0)
        self.order = Order.objects.create(
            order_number='IM-ORD-BREVO01',
            customer_name='Tariq Ahmed',
            customer_mobile='9876543210',
            customer_email='tariq@gmail.com',
            fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
            payment_method=Order.PaymentMethod.PAY_ON_DELIVERY,
            payment_status=Order.PaymentStatus.PENDING,
            order_status=Order.OrderStatus.PENDING,
            building_details='10A',
            street_locality='Brigade Road',
            area='Ashok Nagar',
            city='Bengaluru',
            state='Karnataka',
            pin_code='560001',
            subtotal=Decimal('69999.00'),
            total=Decimal('69999.00'),
        )

    def _create_outbox(self, *, key_suffix='1', recipient='tariq@gmail.com', event='order_placed'):
        from .models import EmailOutbox
        from .outbox import queue_email_outbox_event

        entry, _ = queue_email_outbox_event(
            idempotency_key=f'orders:order:{self.order.id}:{event}:{key_suffix}',
            source_app=EmailOutbox.SourceApp.ORDERS,
            source_entity_id=f'order:{self.order.id}',
            event_type=event,
            audience=EmailOutbox.Audience.CUSTOMER,
            recipient_email=recipient,
            order=self.order,
        )
        return entry

    def test_brevo_201_acceptance_headers_sanitization_and_webhook_delivery_confirmation(self):
        import io as pyio
        from django.utils import timezone
        from .models import EmailOutbox, EmailWebhookEvent
        from .outbox import dispatch_email_outbox_entry

        entry = self._create_outbox(key_suffix='accept1')
        captured = {}

        class _MockResp:
            status = 201
            def __init__(self, body_dict):
                self._raw = json.dumps(body_dict).encode('utf-8')
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=10):
            captured['url'] = req.full_url
            captured['timeout'] = timeout
            captured['api_key'] = req.headers.get('Api-key')
            captured['payload'] = json.loads(req.data.decode('utf-8'))
            return _MockResp({'messageId': '<msg-brevo-201@smtp.brevo>'})

        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=fake_urlopen):
            updated = dispatch_email_outbox_entry(entry.id)

        self.assertEqual(captured['url'], 'https://api.brevo.com/v3/smtp/email')
        self.assertEqual(captured['timeout'], 5)
        self.assertEqual(captured['api_key'], 'xkeysib-top-secret-test-key-999')
        self.assertNotIn('\r', captured['payload']['sender']['name'])
        self.assertNotIn('\n', captured['payload']['sender']['name'])
        self.assertEqual(captured['payload']['replyTo'], {'email': 'support@isramobiles.in'})

        # Acceptance by Brevo is strictly distinct from final DELIVERED status!
        self.assertEqual(updated.status, EmailOutbox.Status.ACCEPTED_BY_PROVIDER)
        self.assertEqual(updated.provider_name, 'brevo')
        self.assertEqual(updated.provider_message_id, '<msg-brevo-201@smtp.brevo>')
        self.assertIsNotNone(updated.provider_accepted_at)
        self.assertIsNone(updated.delivered_at)

        # Brevo webhook fails closed when BREVO_WEBHOOK_TOKEN is unset
        webhook_url = reverse('brevo-webhook')
        self.assertEqual(
            self.client.post(webhook_url, {'event': 'delivered', 'message-id': '<msg-brevo-201@smtp.brevo>'}, format='json').status_code,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

        # With token configured: reject missing/bad bearer, accept valid bearer, deduplicate replay
        with override_settings(BREVO_WEBHOOK_TOKEN='webhook-bearer-secret-456'):
            self.assertEqual(
                self.client.post(webhook_url, {'event': 'delivered', 'message-id': '<msg-brevo-201@smtp.brevo>'}, format='json').status_code,
                status.HTTP_401_UNAUTHORIZED,
            )
            self.assertEqual(
                self.client.post(
                    webhook_url,
                    {'event': 'delivered', 'message-id': '<msg-brevo-201@smtp.brevo>'},
                    format='json',
                    HTTP_AUTHORIZATION='Bearer wrong-token',
                ).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            ok_res = self.client.post(
                webhook_url,
                {
                    'event': 'delivered',
                    'message-id': '<msg-brevo-201@smtp.brevo>',
                    'email': 'tariq@gmail.com',
                    'ts_event': 1798690000,
                },
                format='json',
                HTTP_AUTHORIZATION='Bearer webhook-bearer-secret-456',
            )
            self.assertEqual(ok_res.status_code, status.HTTP_200_OK)
            self.assertEqual(ok_res.data['processed'], 1)

            # Duplicate replay does not reprocess
            dup_res = self.client.post(
                webhook_url,
                {
                    'event': 'delivered',
                    'message-id': '<msg-brevo-201@smtp.brevo>',
                    'email': 'tariq@gmail.com',
                    'ts_event': 1798690000,
                },
                format='json',
                HTTP_AUTHORIZATION='Bearer webhook-bearer-secret-456',
            )
            self.assertEqual(dup_res.status_code, status.HTTP_200_OK)
            self.assertEqual(dup_res.data['duplicates'], 1)

            # Post-delivered hard_bounce never downgrades DELIVERED state
            self.client.post(
                webhook_url,
                {
                    'event': 'hard_bounce',
                    'message-id': '<msg-brevo-201@smtp.brevo>',
                    'email': 'tariq@gmail.com',
                    'ts_event': 1798690099,
                },
                format='json',
                HTTP_AUTHORIZATION='Bearer webhook-bearer-secret-456',
            )

        updated.refresh_from_db()
        self.assertEqual(updated.status, EmailOutbox.Status.DELIVERED)
        self.assertIsNotNone(updated.delivered_at)
        self.assertEqual(EmailWebhookEvent.objects.filter(outbox_entry=updated).count(), 2)

        # Hard bounce on a still ACCEPTED_BY_PROVIDER entry moves it to FAILED without auto-retry
        bounced = self._create_outbox(key_suffix='bounce1', recipient='bounce1@gmail.com')
        bounced.status = EmailOutbox.Status.ACCEPTED_BY_PROVIDER
        bounced.provider_name = 'brevo'
        bounced.provider_message_id = '<msg-brevo-bounce1@smtp.brevo>'
        bounced.save(update_fields=['status', 'provider_name', 'provider_message_id'])
        with override_settings(BREVO_WEBHOOK_TOKEN='webhook-bearer-secret-456'):
            b_res = self.client.post(
                webhook_url,
                {
                    'event': 'hard_bounce',
                    'message-id': '<msg-brevo-bounce1@smtp.brevo>',
                    'email': 'bounce1@gmail.com',
                    'reason': 'Mailbox does not exist',
                    'ts_event': 1798690123,
                },
                format='json',
                HTTP_AUTHORIZATION='Bearer webhook-bearer-secret-456',
            )
        self.assertEqual(b_res.status_code, status.HTTP_200_OK)
        bounced.refresh_from_db()
        self.assertEqual(bounced.status, EmailOutbox.Status.FAILED)
        self.assertIsNone(bounced.next_retry_at)
        self.assertIn('Mailbox does not exist', bounced.failure_reason)

    def test_brevo_error_classifications_secret_redaction_and_unknown_never_retried(self):
        import io as pyio
        import urllib.error
        from datetime import timedelta
        from django.core.management import call_command
        from django.utils import timezone
        from .models import EmailOutbox
        from .outbox import dispatch_email_outbox_entry, MAX_EMAIL_RETRY_ATTEMPTS

        # 1. HTTP 401 -> permanent error, next_retry_at=None, API key redacted
        e401 = self._create_outbox(key_suffix='401', recipient='u401@gmail.com')
        err_401 = urllib.error.HTTPError(
            'https://api.brevo.com/v3/smtp/email',
            401,
            'Unauthorized',
            {},
            pyio.BytesIO(b'{"message":"Invalid xkeysib-top-secret-test-key-999"}'),
        )
        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=err_401):
            r401 = dispatch_email_outbox_entry(e401.id)
        self.assertEqual(r401.status, EmailOutbox.Status.FAILED)
        self.assertIsNone(r401.next_retry_at)
        self.assertNotIn('xkeysib-top-secret-test-key-999', r401.failure_reason)

        # 2. HTTP 400 -> permanent error, next_retry_at=None
        e400 = self._create_outbox(key_suffix='400', recipient='u400@gmail.com')
        err_400 = urllib.error.HTTPError(
            'https://api.brevo.com/v3/smtp/email',
            400,
            'Bad Request',
            {},
            pyio.BytesIO(b'{"message":"invalid recipient"}'),
        )
        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=err_400):
            r400 = dispatch_email_outbox_entry(e400.id)
        self.assertEqual(r400.status, EmailOutbox.Status.FAILED)
        self.assertIsNone(r400.next_retry_at)

        # 3. HTTP 402 Quota & 429 Rate limit & 500 Server Error -> transient with backoff next_retry_at
        for code in (402, 429, 502):
            e_tr = self._create_outbox(key_suffix=f'c{code}', recipient=f'u{code}@gmail.com')
            err = urllib.error.HTTPError(
                'https://api.brevo.com/v3/smtp/email',
                code,
                'Transient',
                {},
                pyio.BytesIO(b'{"message":"try later"}'),
            )
            with patch('notifications.email_providers.urllib.request.urlopen', side_effect=err):
                r_tr = dispatch_email_outbox_entry(e_tr.id)
            self.assertEqual(r_tr.status, EmailOutbox.Status.FAILED)
            self.assertIsNotNone(r_tr.next_retry_at)

        # 4. Timeout & Malformed 2xx (missing messageId) -> UNKNOWN, NEVER auto-retried
        e_to = self._create_outbox(key_suffix='timeout', recipient='uto@gmail.com')
        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=TimeoutError('timed out')):
            r_to = dispatch_email_outbox_entry(e_to.id)
        self.assertEqual(r_to.status, EmailOutbox.Status.UNKNOWN)
        self.assertIsNone(r_to.next_retry_at)

        e_bad2xx = self._create_outbox(key_suffix='bad2xx', recipient='ubad@gmail.com')
        class _BadResp:
            status = 201
            def read(self):
                return b'{"ok":true}'
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        with patch('notifications.email_providers.urllib.request.urlopen', return_value=_BadResp()):
            r_bad2xx = dispatch_email_outbox_entry(e_bad2xx.id)
        self.assertEqual(r_bad2xx.status, EmailOutbox.Status.UNKNOWN)

        # 5. retry_failed_emails skips UNKNOWN, skips permanent (401/400), skips not-due backoff, retries due transient
        out_buf = pyio.StringIO()
        call_attempts = []

        class _OkResp:
            status = 201
            def read(self):
                return b'{"messageId":"<recovered@brevo>"}'
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def count_urlopen(req, timeout=10):
            call_attempts.append(json.loads(req.data.decode('utf-8'))['to'][0]['email'])
            return _OkResp()

        # First run respects backoff -> 0 retried immediately
        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=count_urlopen):
            call_command('retry_failed_emails', stdout=out_buf)
        self.assertEqual(call_attempts, [])

        # Make 429 entry due and exhaust 502 attempts to cap
        EmailOutbox.objects.filter(recipient_email='u429@gmail.com').update(
            next_retry_at=timezone.now() - timedelta(seconds=10)
        )
        EmailOutbox.objects.filter(recipient_email='u502@gmail.com').update(
            attempt_count=MAX_EMAIL_RETRY_ATTEMPTS,
            next_retry_at=timezone.now() - timedelta(seconds=10),
        )
        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=count_urlopen):
            call_command('retry_failed_emails', stdout=out_buf)
        # Only u429@gmail.com is retried; u401, u400, u402(not due), u502(max attempts), uto(UNKNOWN), ubad(UNKNOWN) skipped!
        self.assertEqual(call_attempts, ['u429@gmail.com'])
        self.assertEqual(
            EmailOutbox.objects.get(recipient_email='u429@gmail.com').status,
            EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
        )

    def test_admin_retry_action_respects_unknown_and_accepted_protections(self):
        from django.contrib import admin
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from .admin import EmailOutboxAdmin, retry_failed_outbox_action
        from .models import EmailOutbox

        self.assertIn(EmailOutbox, admin.site._registry)
        outbox_admin = admin.site._registry[EmailOutbox]
        self.assertIsInstance(outbox_admin, EmailOutboxAdmin)
        self.assertFalse(outbox_admin.has_add_permission(None))
        self.assertFalse(outbox_admin.has_change_permission(None))
        self.assertFalse(outbox_admin.has_delete_permission(None))

        accepted_e = self._create_outbox(key_suffix='adm1', recipient='a1@gmail.com')
        accepted_e.status = EmailOutbox.Status.ACCEPTED_BY_PROVIDER
        accepted_e.save(update_fields=['status'])

        unknown_e = self._create_outbox(key_suffix='adm2', recipient='a2@gmail.com')
        unknown_e.status = EmailOutbox.Status.UNKNOWN
        unknown_e.save(update_fields=['status'])

        failed_e = self._create_outbox(key_suffix='adm3', recipient='a3@gmail.com')
        failed_e.status = EmailOutbox.Status.FAILED
        failed_e.save(update_fields=['status'])

        req = RequestFactory().post('/admin/notifications/emailoutbox/')
        setattr(req, 'session', 'session')
        setattr(req, '_messages', FallbackStorage(req))

        class _OkResp:
            status = 201
            def read(self):
                return b'{"messageId":"<adm-recovered@brevo>"}'
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        sent_to = []
        def spy_urlopen(req_obj, timeout=10):
            sent_to.append(json.loads(req_obj.data.decode('utf-8'))['to'][0]['email'])
            return _OkResp()

        with patch('notifications.email_providers.urllib.request.urlopen', side_effect=spy_urlopen):
            retry_failed_outbox_action(
                outbox_admin,
                req,
                EmailOutbox.objects.filter(pk__in=[accepted_e.id, unknown_e.id, failed_e.id]),
            )

        self.assertEqual(sent_to, ['a3@gmail.com'])
        failed_e.refresh_from_db()
        unknown_e.refresh_from_db()
        self.assertEqual(failed_e.status, EmailOutbox.Status.ACCEPTED_BY_PROVIDER)
        self.assertEqual(unknown_e.status, EmailOutbox.Status.UNKNOWN)

    def test_brevo_webhook_rejects_outbox_match_on_recipient_or_provider_mismatch(self):
        from django.urls import reverse
        from rest_framework import status
        from .models import EmailOutbox, EmailWebhookEvent

        webhook_url = reverse('brevo-webhook')

        brevo_row = self._create_outbox(key_suffix='wh-rec1', recipient='real@gmail.com')
        brevo_row.status = EmailOutbox.Status.ACCEPTED_BY_PROVIDER
        brevo_row.provider_name = 'brevo'
        brevo_row.provider_message_id = '<msg-brevo-rec1@smtp.brevo>'
        brevo_row.save(update_fields=['status', 'provider_name', 'provider_message_id'])

        apps_row = self._create_outbox(key_suffix='wh-apps1', recipient='apps@gmail.com')
        apps_row.status = EmailOutbox.Status.ACCEPTED_BY_PROVIDER
        apps_row.provider_name = 'apps_script'
        apps_row.provider_message_id = '<msg-apps-1@script.google>'
        apps_row.save(update_fields=['status', 'provider_name', 'provider_message_id'])

        with override_settings(BREVO_WEBHOOK_TOKEN='webhook-bearer-secret-456'):
            mismatch_res = self.client.post(
                webhook_url,
                [
                    {
                        'event': 'hard_bounce',
                        'message-id': '<msg-brevo-rec1@smtp.brevo>',
                        'email': 'spoofed@evil.example',
                        'reason': 'Mismatch',
                        'ts_event': 1798690201,
                    },
                    {
                        'event': 'hard_bounce',
                        'message-id': '<msg-brevo-rec1@smtp.brevo>',
                        'ts_event': 1798690202,
                    },
                    {
                        'event': 'delivered',
                        'message-id': '<msg-apps-1@script.google>',
                        'email': 'apps@gmail.com',
                        'ts_event': 1798690203,
                    },
                ],
                format='json',
                HTTP_AUTHORIZATION='Bearer webhook-bearer-secret-456',
            )

        self.assertEqual(mismatch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(mismatch_res.data['processed'], 0)
        self.assertEqual(mismatch_res.data['unmatched'], 3)

        brevo_row.refresh_from_db()
        apps_row.refresh_from_db()
        self.assertEqual(brevo_row.status, EmailOutbox.Status.ACCEPTED_BY_PROVIDER)
        self.assertEqual(apps_row.status, EmailOutbox.Status.ACCEPTED_BY_PROVIDER)
        self.assertEqual(EmailWebhookEvent.objects.filter(outbox_entry=brevo_row).count(), 0)
        self.assertEqual(EmailWebhookEvent.objects.filter(outbox_entry=apps_row).count(), 0)

    def test_stale_sending_lock_respects_configured_timeout_bounds(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import EmailOutbox
        from .outbox import retry_eligible_email_outbox_entries

        entry = self._create_outbox(key_suffix='timeout-lock', recipient='slowlock@gmail.com')
        entry.status = EmailOutbox.Status.SENDING
        entry.attempt_count = 1
        entry.last_attempt_at = timezone.now() - timedelta(minutes=6)
        entry.save(update_fields=['status', 'attempt_count', 'last_attempt_at'])

        sent_to = []

        class _OkResp:
            status = 201
            def read(self):
                return b'{"messageId":"<timeout-lock-recovered@brevo>"}'
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def spy_urlopen(req_obj, timeout=10):
            sent_to.append(json.loads(req_obj.data.decode('utf-8'))['to'][0]['email'])
            return _OkResp()

        # When configured provider timeout is 400s (+60s floor = 460s), a 6-minute lock is NOT stale yet.
        with override_settings(BREVO_API_TIMEOUT_SECONDS=400):
            with patch('notifications.email_providers.urllib.request.urlopen', side_effect=spy_urlopen):
                counts_protected = retry_eligible_email_outbox_entries(limit=10)
        self.assertEqual(counts_protected['checked'], 0)
        self.assertEqual(sent_to, [])

        # Once past timeout + 60s, the stale SENDING lock is safely reclaimed.
        entry.last_attempt_at = timezone.now() - timedelta(seconds=500)
        entry.save(update_fields=['last_attempt_at'])
        with override_settings(BREVO_API_TIMEOUT_SECONDS=400):
            with patch('notifications.email_providers.urllib.request.urlopen', side_effect=spy_urlopen):
                counts_reclaimed = retry_eligible_email_outbox_entries(limit=10)
        self.assertEqual(counts_reclaimed['accepted'], 1)
        self.assertEqual(sent_to, ['slowlock@gmail.com'])
