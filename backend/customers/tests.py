from datetime import timedelta
from decimal import Decimal
import io
import json
from unittest.mock import patch
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase
from catalogue.models import Category, Product, ProductVariant
from inventory.models import Inventory
from orders.models import Order
from .email_otp import (
    EmailDeliveryError,
    GoogleAppsScriptEmailOTPProvider,
    InMemoryEmailOTPProvider,
)
from .models import Customer, EmailOTP
from .otp import generate_secure_otp, hash_otp, verify_otp_hash


class _FakeHTTPResponse:
    def __init__(self, status_code=200, body=None):
        self.status = status_code
        self._raw = json.dumps(body or {}).encode('utf-8')

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


@override_settings(EMAIL_OTP_DELIVERY_BACKEND='in_memory')
class CustomerAuthAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.request_otp_url = reverse('auth-request-otp')
        self.verify_otp_url = reverse('auth-verify-otp')
        self.logout_url = reverse('auth-logout')
        self.me_url = reverse('auth-me')
        self.csrf_url = reverse('auth-csrf')

    def _request_otp_and_capture(self, email='customer@gmail.com'):
        before_len = len(InMemoryEmailOTPProvider.outbox)
        response = self.client.post(
            self.request_otp_url,
            {'email': email},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), before_len + 1)
        return response, InMemoryEmailOTPProvider.outbox[-1]['otp_code']

    def test_otp_generation_and_hashing_never_stores_plaintext(self):
        otp_code = generate_secure_otp()
        self.assertRegex(otp_code, r'^\d{6}$')

        otp_hash = hash_otp('customer@gmail.com', otp_code)
        self.assertNotIn(otp_code, otp_hash)
        self.assertTrue(verify_otp_hash('CUSTOMER@GMAIL.COM', otp_code, otp_hash))
        self.assertFalse(verify_otp_hash('other@gmail.com', otp_code, otp_hash))

    def test_request_otp_normalizes_email_and_never_returns_otp(self):
        response, otp_code = self._request_otp_and_capture('  Customer.Test@Gmail.COM  ')
        self.assertNotIn(otp_code, str(response.data))
        self.assertNotIn('otp', response.data)

        record = EmailOTP.objects.get()
        self.assertEqual(record.email, 'customer.test@gmail.com')
        self.assertNotEqual(record.otp_hash, otp_code)
        self.assertNotIn(otp_code, record.otp_hash)

    def test_invalid_email_rejected(self):
        for bad_email in ('not-an-email', 'customer@', '@gmail.com', 'user@localhost', 'user@domain', '   '):
            response = self.client.post(
                self.request_otp_url,
                {'email': bad_email},
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(EmailOTP.objects.count(), 0)

    def test_new_customer_creation_and_existing_customer_login(self):
        _, otp1 = self._request_otp_and_capture('User.One@Gmail.com')
        verify_res = self.client.post(
            self.verify_otp_url,
            {'email': 'user.one@gmail.com', 'otp': otp1},
            format='json',
        )
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_res.data['is_new_customer'])
        self.assertEqual(verify_res.data['customer']['email'], 'user.one@gmail.com')
        self.assertEqual(verify_res.data['customer']['mobile_number'], '')

        customer = Customer.objects.get(email='user.one@gmail.com')
        self.assertIsNone(customer.mobile_number)
        self.assertFalse(customer.user.has_usable_password())

        # Verify HttpOnly session cookie was set
        self.assertIn('sessionid', verify_res.cookies)
        self.assertTrue(verify_res.cookies['sessionid']['httponly'])

        # Logout and log back in as existing customer
        self.client.post(self.logout_url)

        # Backdate first OTP so resend cooldown has elapsed
        EmailOTP.objects.update(created_at=timezone.now() - timedelta(seconds=120))

        _, otp2 = self._request_otp_and_capture('user.one@gmail.com')
        login_res = self.client.post(
            self.verify_otp_url,
            {'email': 'USER.ONE@GMAIL.COM', 'otp': otp2},
            format='json',
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertFalse(login_res.data['is_new_customer'])
        self.assertEqual(Customer.objects.count(), 1)

    def test_request_otp_response_is_identical_for_new_and_existing_accounts(self):
        res_new, _ = self._request_otp_and_capture('new.user@gmail.com')
        Customer.get_or_create_for_email('existing.user@gmail.com')
        res_existing, _ = self._request_otp_and_capture('existing.user@gmail.com')

        self.assertEqual(res_new.data, res_existing.data)

    def test_invalid_otp_and_max_attempts_lockout(self):
        _, real_otp = self._request_otp_and_capture('lockout@gmail.com')
        wrong_otp = '000000' if real_otp != '000000' else '111111'

        for _ in range(5):
            res = self.client.post(
                self.verify_otp_url,
                {'email': 'lockout@gmail.com', 'otp': wrong_otp},
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        otp_record = EmailOTP.objects.get()
        self.assertEqual(otp_record.attempt_count, 5)
        self.assertTrue(otp_record.is_invalidated)

        # Even with the right OTP on the 6th attempt, verification must fail
        sixth = self.client.post(
            self.verify_otp_url,
            {'email': 'lockout@gmail.com', 'otp': real_otp},
            format='json',
        )
        self.assertEqual(sixth.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Customer.objects.count(), 0)

    def test_expired_otp_cannot_be_verified(self):
        _, otp_code = self._request_otp_and_capture('expired@gmail.com')
        EmailOTP.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        res = self.client.post(
            self.verify_otp_url,
            {'email': 'expired@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(EmailOTP.objects.get().is_invalidated)

    def test_otp_cannot_be_reused_after_verification(self):
        _, otp_code = self._request_otp_and_capture('reuse@gmail.com')
        ok_res = self.client.post(
            self.verify_otp_url,
            {'email': 'reuse@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)

        reuse_res = self.client.post(
            self.verify_otp_url,
            {'email': 'reuse@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(reuse_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_issuing_new_otp_invalidates_previous_otp(self):
        _, first_otp = self._request_otp_and_capture('rotate@gmail.com')
        EmailOTP.objects.update(created_at=timezone.now() - timedelta(seconds=70))

        _, second_otp = self._request_otp_and_capture('rotate@gmail.com')
        first_record = EmailOTP.objects.order_by('created_at').first()
        self.assertTrue(first_record.is_invalidated)

        if first_otp != second_otp:
            fail_res = self.client.post(
                self.verify_otp_url,
                {'email': 'rotate@gmail.com', 'otp': first_otp},
                format='json',
            )
            self.assertEqual(fail_res.status_code, status.HTTP_400_BAD_REQUEST)

        ok_res = self.client.post(
            self.verify_otp_url,
            {'email': 'rotate@gmail.com', 'otp': second_otp},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)

    def test_resend_cooldown_and_window_rate_limiting(self):
        self._request_otp_and_capture('ratelimit@gmail.com')

        cooldown_res = self.client.post(
            self.request_otp_url,
            {'email': 'ratelimit@gmail.com'},
            format='json',
        )
        self.assertEqual(cooldown_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn('retry_after', cooldown_res.data)

        for _ in range(4):
            EmailOTP.objects.update(
                created_at=timezone.now() - timedelta(seconds=65)
            )
            self._request_otp_and_capture('ratelimit@gmail.com')

        EmailOTP.objects.order_by('-created_at').filter(
            id=EmailOTP.objects.order_by('-created_at').first().id
        ).update(created_at=timezone.now() - timedelta(seconds=65))

        limit_res = self.client.post(
            self.request_otp_url,
            {'email': 'ratelimit@gmail.com'},
            format='json',
        )
        self.assertEqual(limit_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_apps_script_provider_posts_json_and_handles_failures(self):
        captured = {}

        def fake_urlopen(request_obj, timeout=12):
            captured['url'] = request_obj.full_url
            captured['payload'] = json.loads(request_obj.data.decode('utf-8'))
            return _FakeHTTPResponse(200, {'status': 'success'})

        provider = GoogleAppsScriptEmailOTPProvider(
            webhook_url='https://script.google.com/macros/s/demo/exec',
            secret='top-secret-key',
        )
        with patch('customers.email_otp.urllib.request.urlopen', side_effect=fake_urlopen):
            provider.send_otp('buyer@gmail.com', '654321', expiry_minutes=5)

        self.assertEqual(captured['url'], 'https://script.google.com/macros/s/demo/exec')
        self.assertEqual(captured['payload']['secret'], 'top-secret-key')
        self.assertEqual(captured['payload']['to'], 'buyer@gmail.com')
        self.assertEqual(captured['payload']['otp'], '654321')
        self.assertEqual(captured['payload']['expiry_minutes'], 5)

        with patch(
            'customers.email_otp.urllib.request.urlopen',
            return_value=_FakeHTTPResponse(200, {'status': 'error', 'message': 'Unauthorized'}),
        ):
            with self.assertRaises(EmailDeliveryError):
                provider.send_otp('buyer@gmail.com', '654321', expiry_minutes=5)

    @override_settings(
        DEBUG=False,
        EMAIL_OTP_DELIVERY_BACKEND='',
        OTP_DELIVERY_BACKEND='',
        GOOGLE_APPS_SCRIPT_OTP_URL='',
        GOOGLE_APPS_SCRIPT_OTP_SECRET='',
    )
    def test_production_fails_safely_without_email_provider(self):
        res = self.client.post(
            self.request_otp_url,
            {'email': 'prod@gmail.com'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(EmailOTP.objects.count(), 0)

    @override_settings(DEBUG=False, EMAIL_OTP_DELIVERY_BACKEND='console')
    def test_production_refuses_console_otp_fallback(self):
        res = self.client.post(
            self.request_otp_url,
            {'email': 'prod@gmail.com'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(EmailOTP.objects.count(), 0)

    def test_unauthenticated_restrictions_optional_mobile_and_logout(self):
        self.assertEqual(
            self.client.get(self.me_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.patch(
                self.me_url,
                {'mobile_number': '9876543210'},
                format='json',
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(self.logout_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Authenticate via email OTP
        _, otp_code = self._request_otp_and_capture('me@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'me@gmail.com', 'otp': otp_code},
            format='json',
        )

        me_res = self.client.get(self.me_url)
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data['email'], 'me@gmail.com')
        self.assertEqual(me_res.data['mobile_number'], '')
        self.assertNotIn('otp_hash', me_res.data)

        # Invalid mobile rejected
        bad_mobile_res = self.client.patch(
            self.me_url,
            {'mobile_number': '12345'},
            format='json',
        )
        self.assertEqual(bad_mobile_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Optional contact mobile can be saved via PATCH /me/, email stays immutable
        patch_res = self.client.patch(
            self.me_url,
            {'mobile_number': '+91 98765-43210', 'email': 'hacker@gmail.com'},
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['mobile_number'], '9876543210')
        self.assertEqual(patch_res.data['email'], 'me@gmail.com')

        # Blank clears optional contact mobile on profile
        clear_res = self.client.patch(
            self.me_url,
            {'mobile_number': ''},
            format='json',
        )
        self.assertEqual(clear_res.status_code, status.HTTP_200_OK)
        self.assertEqual(clear_res.data['mobile_number'], '')

        # Logout invalidates session
        logout_res = self.client.post(self.logout_url)
        self.assertEqual(logout_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.get(self.me_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_csrf_protection_enforced_on_authenticated_mutations(self):
        csrf_client = APIClient(enforce_csrf_checks=True)
        _, otp_code = self._request_otp_and_capture('csrf@gmail.com')

        csrf_client.post(
            self.verify_otp_url,
            {'email': 'csrf@gmail.com', 'otp': otp_code},
            format='json',
        )

        # Missing CSRF token fails with 403
        no_csrf = csrf_client.patch(
            self.me_url,
            {'mobile_number': '9876543210'},
            format='json',
        )
        self.assertEqual(no_csrf.status_code, status.HTTP_403_FORBIDDEN)

        # Fetch CSRF cookie & send X-CSRFToken -> succeeds
        csrf_res = csrf_client.get(self.csrf_url)
        csrf_token = csrf_res.data['csrfToken']
        ok_patch = csrf_client.patch(
            self.me_url,
            {'mobile_number': '9876543210'},
            format='json',
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(ok_patch.status_code, status.HTTP_200_OK)

    def test_inactive_customer_blocked_from_login_and_session(self):
        customer, _ = Customer.get_or_create_for_email('inactive@gmail.com')
        customer.is_active = False
        customer.save()

        _, otp_code = self._request_otp_and_capture('inactive@gmail.com')
        verify_res = self.client.post(
            self.verify_otp_url,
            {'email': 'inactive@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(verify_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_checkout_requires_authentication_and_mobile_while_preserving_historical_guest_orders(self):
        category = Category.objects.create(name='Phones', slug='phones')
        product = Product.objects.create(
            name='Test Phone',
            slug='test-phone',
            category=category,
        )
        variant = ProductVariant.objects.create(
            product=product,
            sku='TP-128',
            price=Decimal('15000.00'),
        )
        inv = Inventory.objects.create(
            variant=variant,
            on_hand_stock=5,
            low_stock_threshold=2,
            is_configured=True,
        )
        order_url = reverse('order-create')

        # Pre-existing historical guest order remains intact and accessible via its guest token
        historical_guest_order = Order(
            customer=None,
            customer_name='Historical Guest User',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
            subtotal=Decimal('15000.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('15000.00'),
        )
        historical_guest_token = historical_guest_order.set_guest_access_token()
        historical_guest_order.save()

        # 1. New unauthenticated checkout MUST be rejected (401) and reserve 0 stock
        unauth_res = self.client.post(
            order_url,
            {
                'customer_name': 'Guest User',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(unauth_res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(Order.objects.count(), 1)
        inv.refresh_from_db()
        self.assertEqual(inv.reserved_stock, 0)

        # 2. Inactive customer session is rejected cleanly and NEVER falls back to guest checkout
        inactive_cust, _ = Customer.get_or_create_for_email('inactive_buyer@gmail.com')
        inactive_cust.is_active = False
        inactive_cust.save(update_fields=['is_active'])
        self.client.force_authenticate(user=inactive_cust.user)
        inactive_res = self.client.post(
            order_url,
            {
                'customer_name': 'Inactive User',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertIn(
            inactive_res.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )
        self.assertEqual(Order.objects.count(), 1)
        self.client.force_authenticate(user=None)

        # 3. Authenticate via email OTP (no saved mobile number yet)
        _, otp_code = self._request_otp_and_capture('buyer@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'buyer@gmail.com', 'otp': otp_code},
            format='json',
        )

        # Order without customer_mobile MUST be rejected even for logged-in email customers
        with self.settings(
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_test_cust',
            RAZORPAY_KEY_SECRET='rzp_sec_cust',
        ):
            missing_mobile_res = self.client.post(
                order_url,
                {
                    'customer_name': 'Auth User',
                    'customer_mobile': '',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                    'pickup_time': '14:00',
                    'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
                },
                format='json',
            )
            self.assertEqual(missing_mobile_res.status_code, status.HTTP_400_BAD_REQUEST)

            # Authenticated customer checkout providing mandatory mobile links Order.customer
            auth_res = self.client.post(
                order_url,
                {
                    'customer_name': 'Auth User',
                    'customer_mobile': '+91 91234-56789',
                    'customer_email': 'buyer@gmail.com',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': (timezone.localdate() + timedelta(days=1)).isoformat(),
                    'pickup_time': '14:00',
                    'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
                },
                format='json',
            )
        self.assertEqual(auth_res.status_code, status.HTTP_201_CREATED)
        auth_order = Order.objects.get(order_number=auth_res.data['order_number'])
        self.assertEqual(auth_order.customer.email, 'buyer@gmail.com')
        self.assertEqual(auth_order.customer_mobile, '9123456789')
        self.assertNotIn('guest_access_token', auth_res.data)

        # Historical guest order remains untouched with its existing guest token
        historical_guest_order.refresh_from_db()
        self.assertIsNone(historical_guest_order.customer)
        self.assertTrue(historical_guest_order.verify_guest_access_token(historical_guest_token))

    def test_profile_name_and_mobile_update_in_my_account(self):
        _, otp_code = self._request_otp_and_capture('profile@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'profile@gmail.com', 'otp': otp_code},
            format='json',
        )

        patch_res = self.client.patch(
            self.me_url,
            {
                'name': '  Syed   Farhan  ',
                'mobile_number': '+91 98765-43210',
                'email': 'ignored@gmail.com',
            },
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['name'], 'Syed Farhan')
        self.assertEqual(patch_res.data['mobile_number'], '9876543210')
        self.assertEqual(patch_res.data['email'], 'profile@gmail.com')

        # Clearing mobile & updating name keeps email intact
        clear_res = self.client.patch(
            self.me_url,
            {'name': 'Farhan Ahmed', 'mobile_number': ''},
            format='json',
        )
        self.assertEqual(clear_res.status_code, status.HTTP_200_OK)
        self.assertEqual(clear_res.data['name'], 'Farhan Ahmed')
        self.assertEqual(clear_res.data['mobile_number'], '')
        self.assertEqual(clear_res.data['email'], 'profile@gmail.com')

    def test_authenticated_otp_verified_email_change_and_security_checks(self):
        change_request_url = reverse('auth-email-change-request')
        change_verify_url = reverse('auth-email-change-verify')

        # 1. Unauthenticated requests rejected
        self.assertEqual(
            self.client.post(change_request_url, {'email': 'new@gmail.com'}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(change_verify_url, {'email': 'new@gmail.com', 'otp': '123456'}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Create another customer owning taken@gmail.com
        Customer.get_or_create_for_email('taken@gmail.com')

        # Log in as primary@gmail.com
        _, login_otp = self._request_otp_and_capture('primary@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'primary@gmail.com', 'otp': login_otp},
            format='json',
        )

        # 2. Same email or email belonging to another account rejected cleanly
        same_res = self.client.post(
            change_request_url,
            {'email': 'PRIMARY@gmail.com'},
            format='json',
        )
        self.assertEqual(same_res.status_code, status.HTTP_400_BAD_REQUEST)

        taken_res = self.client.post(
            change_request_url,
            {'email': 'taken@gmail.com'},
            format='json',
        )
        self.assertEqual(taken_res.status_code, status.HTTP_400_BAD_REQUEST)

        # 3. Request OTP to new email address
        before_len = len(InMemoryEmailOTPProvider.outbox)
        req_res = self.client.post(
            change_request_url,
            {'email': 'updated.user@gmail.com'},
            format='json',
        )
        self.assertEqual(req_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), before_len + 1)
        new_email_otp = InMemoryEmailOTPProvider.outbox[-1]['otp_code']

        # Wrong OTP does not change customer email
        wrong_otp = '000000' if new_email_otp != '000000' else '111111'
        bad_verify = self.client.post(
            change_verify_url,
            {'email': 'updated.user@gmail.com', 'otp': wrong_otp},
            format='json',
        )
        self.assertEqual(bad_verify.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(self.me_url).data['email'], 'primary@gmail.com')

        # 4. Valid OTP updates email on Customer + User without creating duplicate customer
        ok_verify = self.client.post(
            change_verify_url,
            {'email': 'UPDATED.USER@GMAIL.COM', 'otp': new_email_otp},
            format='json',
        )
        self.assertEqual(ok_verify.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_verify.data['customer']['email'], 'updated.user@gmail.com')
        self.assertEqual(Customer.objects.filter(email='primary@gmail.com').count(), 0)
        self.assertEqual(Customer.objects.filter(email='updated.user@gmail.com').count(), 1)
        self.assertEqual(Customer.objects.count(), 2)

        # OTP cannot be replayed after email change
        replay_res = self.client.post(
            change_verify_url,
            {'email': 'updated.user@gmail.com', 'otp': new_email_otp},
            format='json',
        )
        self.assertEqual(replay_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_csrf_protection_enforced_on_email_change_endpoints(self):
        csrf_client = APIClient(enforce_csrf_checks=True)
        _, otp_code = self._request_otp_and_capture('csrfemail@gmail.com')
        csrf_client.post(
            self.verify_otp_url,
            {'email': 'csrfemail@gmail.com', 'otp': otp_code},
            format='json',
        )

        no_csrf = csrf_client.post(
            reverse('auth-email-change-request'),
            {'email': 'csrfnext@gmail.com'},
            format='json',
        )
        self.assertEqual(no_csrf.status_code, status.HTTP_403_FORBIDDEN)

        csrf_token = csrf_client.get(self.csrf_url).data['csrfToken']
        with_csrf = csrf_client.post(
            reverse('auth-email-change-request'),
            {'email': 'csrfnext@gmail.com'},
            format='json',
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(with_csrf.status_code, status.HTTP_200_OK)


class Phase2AOtpDeliveryArchitectureTests(APITransactionTestCase):
    def setUp(self):
        InMemoryEmailOTPProvider.outbox.clear()
        self.request_otp_url = reverse('auth-request-otp')
        self.verify_otp_url = reverse('auth-verify-otp')

    @override_settings(
        EMAIL_DELIVERY_BACKEND='brevo',
        BREVO_API_KEY='xkeysib-secret-otp-token',
        BREVO_SENDER_EMAIL='no-reply@isramobiles.in',
        BREVO_SENDER_NAME='ISRA MOBILES',
        GOOGLE_APPS_SCRIPT_OTP_URL='https://script.google.com/macros/s/demo/exec',
        GOOGLE_APPS_SCRIPT_OTP_SECRET='apps-secret',
    )
    def test_otp_persisted_before_http_send_runs_outside_transaction_and_uses_brevo_only(self):
        observed_state = {}

        def fake_urlopen(request_obj, timeout=10):
            observed_state['in_atomic'] = connection.in_atomic_block
            observed_state['otp_count_during_http'] = EmailOTP.objects.filter(
                email='otptxn@gmail.com',
                is_invalidated=False,
            ).count()
            observed_state['url'] = request_obj.full_url
            observed_state['api_key'] = request_obj.headers.get('Api-key')
            return _FakeHTTPResponse(201, {'messageId': '<brevo-otp-1@isramobiles>'})

        with patch(
            'customers.email_otp.urllib.request.urlopen',
            side_effect=fake_urlopen,
        ):
            res = self.client.post(
                self.request_otp_url,
                {'email': 'otptxn@gmail.com'},
                format='json',
            )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(observed_state['in_atomic'])
        self.assertEqual(observed_state['otp_count_during_http'], 1)
        self.assertEqual(observed_state['url'], 'https://api.brevo.com/v3/smtp/email')
        self.assertEqual(observed_state['api_key'], 'xkeysib-secret-otp-token')

    @override_settings(
        EMAIL_DELIVERY_BACKEND='brevo',
        BREVO_API_KEY='xkeysib-secret-otp-token',
        BREVO_SENDER_EMAIL='no-reply@isramobiles.in',
        GOOGLE_APPS_SCRIPT_OTP_URL='https://script.google.com/macros/s/demo/exec',
        GOOGLE_APPS_SCRIPT_OTP_SECRET='apps-secret',
    )
    def test_brevo_otp_failure_invalidates_otp_and_never_falls_back_to_apps_script(self):
        called_urls = []

        def fake_urlopen(request_obj, timeout=10):
            called_urls.append(request_obj.full_url)
            raise TimeoutError('read timed out')

        with patch('customers.email_otp.urllib.request.urlopen', side_effect=fake_urlopen):
            res = self.client.post(
                self.request_otp_url,
                {'email': 'failotp@gmail.com'},
                format='json',
            )

        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(called_urls, ['https://api.brevo.com/v3/smtp/email'])
        otp_row = EmailOTP.objects.get(email='failotp@gmail.com')
        self.assertTrue(otp_row.is_invalidated)
        self.assertFalse(otp_row.is_used)

    @override_settings(
        DEBUG=False,
        EMAIL_DELIVERY_BACKEND='brevo',
        BREVO_API_KEY='',
        BREVO_SENDER_EMAIL='',
    )
    def test_unconfigured_brevo_backend_fails_safely_before_creating_otp(self):
        res = self.client.post(
            self.request_otp_url,
            {'email': 'nobrevokey@gmail.com'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(EmailOTP.objects.count(), 0)

    @override_settings(
        EMAIL_DELIVERY_BACKEND='console',
        DEBUG=True,
    )
    def test_console_otp_never_logs_raw_otp_in_logger(self):
        with self.assertLogs('notifications.email_providers', level='INFO') as captured:
            res = self.client.post(
                self.request_otp_url,
                {'email': 'devlog@gmail.com'},
                format='json',
            )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        combined = '\n'.join(captured.output)
        self.assertNotIn('->', combined)
        self.assertRegex(combined, r'Development OTP issued for devlog@gmail\.com')


@override_settings(
    GOOGLE_OAUTH_CLIENT_ID='test-client-123.apps.googleusercontent.com',
    EMAIL_DELIVERY_BACKEND='in_memory',
)
class GoogleSignInAndLinkingTests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.config_url = reverse('auth-config')
        self.google_auth_url = reverse('auth-google')
        self.google_link_url = reverse('auth-google-link')
        self.me_url = reverse('auth-me')
        self.logout_url = reverse('auth-logout')
        self.csrf_url = reverse('auth-csrf')
        self.request_otp_url = reverse('auth-request-otp')
        self.verify_otp_url = reverse('auth-verify-otp')

    def _valid_claims(self, **overrides):
        now_ts = timezone.now().timestamp()
        claims = {
            'iss': 'https://accounts.google.com',
            'aud': 'test-client-123.apps.googleusercontent.com',
            'sub': 'google-sub-10001',
            'email': 'NewGoogleUser@gmail.com',
            'email_verified': True,
            'name': 'Amina Siddiqui',
            'exp': now_ts + 3600,
        }
        claims.update(overrides)
        return claims

    def test_auth_config_endpoint_and_unconfigured_google_guard(self):
        res = self.client.get(self.config_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data['google_sign_in_enabled'])
        self.assertEqual(
            res.data['google_oauth_client_id'],
            'test-client-123.apps.googleusercontent.com',
        )

        with override_settings(GOOGLE_OAUTH_CLIENT_ID=''):
            cfg_off = self.client.get(self.config_url)
            self.assertFalse(cfg_off.data['google_sign_in_enabled'])
            auth_off = self.client.post(
                self.google_auth_url,
                {'credential': 'any.token.here'},
                format='json',
            )
            self.assertEqual(auth_off.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_token_validation_rejects_invalid_expired_issuer_audience_unverified_and_missing_claims(self):
        from google.auth.exceptions import GoogleAuthError as GoogleLibraryAuthError

        # 1. Invalid signature / library rejection
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            side_effect=ValueError('Wrong number of segments / bad signature'),
        ):
            r = self.client.post(self.google_auth_url, {'credential': 'bad.sig.tok'}, format='json')
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)

        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            side_effect=GoogleLibraryAuthError('Certificate fetch failed'),
        ):
            r = self.client.post(self.google_auth_url, {'credential': 'bad.cert.tok'}, format='json')
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)

        # 2. Claim-level rejections (wrong issuer, wrong aud, expired, missing sub, unverified email, missing email/exp)
        invalid_claim_sets = [
            self._valid_claims(iss='https://evil.example.com'),
            self._valid_claims(aud='other-client.apps.googleusercontent.com'),
            self._valid_claims(exp=timezone.now().timestamp() - 120),
            self._valid_claims(exp=None),
            self._valid_claims(sub=''),
            self._valid_claims(email_verified=False),
            self._valid_claims(email_verified='true'),
            self._valid_claims(email=''),
        ]
        for bad_claims in invalid_claim_sets:
            with patch(
                'customers.google_auth.google_id_token.verify_oauth2_token',
                return_value=bad_claims,
            ):
                res = self.client.post(
                    self.google_auth_url,
                    {'credential': 'crafted.jwt.token'},
                    format='json',
                )
                self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED, bad_claims)
        self.assertEqual(Customer.objects.count(), 0)

    def test_new_google_customer_creation_existing_google_login_and_downstream_sessions(self):
        from customers.models import CustomerGoogleIdentity
        from catalogue.models import Brand, Category, Product, ProductVariant
        from inventory.models import Inventory

        claims = self._valid_claims(sub='google-sub-2001', email='BuyerOne@Gmail.com')

        # 1. Scenario A: New customer created with verified email & Google identity; ignores spoofed email field
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=claims,
        ):
            res = self.client.post(
                self.google_auth_url,
                {
                    'credential': 'valid.google.jwt.token.secret123',
                    'email': 'attacker-spoof@gmail.com',
                },
                format='json',
            )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data['is_new_customer'])
        self.assertEqual(res.data['customer']['email'], 'buyerone@gmail.com')
        self.assertTrue(res.data['customer']['is_email_verified'])
        self.assertTrue(res.data['customer']['has_google_linked'])
        self.assertNotIn('provider_subject', res.data['customer'])
        self.assertNotIn('google-sub-2001', json.dumps(res.data))

        cust = Customer.objects.get(email='buyerone@gmail.com')
        self.assertTrue(cust.is_email_verified)
        self.assertIsNotNone(cust.email_verified_at)
        self.assertEqual(cust.user.first_name, 'Amina Siddiqui')
        identity = CustomerGoogleIdentity.objects.get(customer=cust)
        self.assertEqual(identity.provider_subject, 'google-sub-2001')

        # Works identically with /api/auth/me/, orders checkout, /api/orders/my/, /api/notifications/
        me_res = self.client.get(self.me_url)
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data['email'], 'buyerone@gmail.com')

        cat = Category.objects.create(name='Smartphones', slug='gauth-phones')
        brand = Brand.objects.create(name='ISRA', slug='gauth-isra')
        prod = Product.objects.create(name='Test Phone', slug='gauth-phone', category=cat, brand=brand, is_active=True)
        var = ProductVariant.objects.create(product=prod, sku='GAUTH-1', attributes={'Color': 'Black'}, price=Decimal('9999.00'), is_active=True)
        Inventory.objects.create(variant=var, on_hand_stock=5, reserved_stock=0)

        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        with self.settings(
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_test_gauth',
            RAZORPAY_KEY_SECRET='rzp_sec_gauth',
        ):
            ord_res = self.client.post(
                reverse('order-create'),
                {
                    'customer_name': 'Amina Siddiqui',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'pickup_date': tomorrow,
                    'pickup_time': '12:00',
                    'items': [{'product_id': prod.id, 'variant_id': var.id, 'quantity': 1}],
                },
                format='json',
            )
        self.assertEqual(ord_res.status_code, status.HTTP_201_CREATED)
        my_orders = self.client.get(reverse('my-orders-list'))
        self.assertEqual(my_orders.status_code, status.HTTP_200_OK)
        self.assertEqual(my_orders.data['count'], 1)
        notif_res = self.client.get(reverse('notification-list'))
        self.assertEqual(notif_res.status_code, status.HTTP_200_OK)

        # Logout clears session cleanly
        self.assertEqual(self.client.post(self.logout_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(self.me_url).status_code, status.HTTP_401_UNAUTHORIZED)

        # 2. Scenario B: Existing Google-linked customer signs in by sub without creating duplicate customer
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='google-sub-2001', email='alias-or-same@gmail.com'),
        ):
            res2 = self.client.post(
                self.google_auth_url,
                {'credential': 'valid.google.jwt.2'},
                format='json',
            )
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertFalse(res2.data['is_new_customer'])
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(CustomerGoogleIdentity.objects.count(), 1)

    def test_existing_otp_customer_cannot_auto_merge_and_requires_explicit_linking_after_otp(self):
        from customers.models import CustomerGoogleIdentity

        # Existing customer created through Email OTP
        existing_cust, _ = Customer.get_or_create_for_email('otpfan@gmail.com')

        # Scenario C: Unlinked matching-email Google login refuses automatic merge (409 google_link_required)
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='google-sub-3001', email='otpfan@gmail.com'),
        ):
            blocked = self.client.post(
                self.google_auth_url,
                {'credential': 'valid.google.jwt'},
                format='json',
            )
        self.assertEqual(blocked.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(blocked.data['code'], 'google_link_required')
        self.assertEqual(CustomerGoogleIdentity.objects.count(), 0)
        self.assertEqual(self.client.get(self.me_url).status_code, status.HTTP_401_UNAUTHORIZED)

        # Linking endpoint rejects unauthenticated requests
        self.assertEqual(
            self.client.post(
                self.google_link_url,
                {'credential': 'valid.google.jwt'},
                format='json',
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Sign in via Email OTP fallback cleanly
        self.client.post(self.request_otp_url, {'email': 'otpfan@gmail.com'}, format='json')
        otp_code = InMemoryEmailOTPProvider.outbox[-1]['otp_code']
        self.assertEqual(
            self.client.post(
                self.verify_otp_url,
                {'email': 'otpfan@gmail.com', 'otp': otp_code},
                format='json',
            ).status_code,
            status.HTTP_200_OK,
        )

        # Linking with mismatched Google email is rejected
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='google-sub-3001', email='different@gmail.com'),
        ):
            mismatch = self.client.post(
                self.google_link_url,
                {'credential': 'valid.mismatch.jwt'},
                format='json',
            )
            self.assertEqual(mismatch.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(CustomerGoogleIdentity.objects.count(), 0)

        # Explicit link with matching verified Google email succeeds
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='google-sub-3001', email='otpfan@gmail.com'),
        ):
            linked = self.client.post(
                self.google_link_url,
                {'credential': 'valid.match.jwt'},
                format='json',
            )
        self.assertEqual(linked.status_code, status.HTTP_200_OK)
        self.assertTrue(linked.data['customer']['has_google_linked'])
        self.assertEqual(CustomerGoogleIdentity.objects.filter(customer=existing_cust).count(), 1)

        # Future Google Sign-In now logs straight into existing_cust
        self.client.post(self.logout_url)
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='google-sub-3001', email='otpfan@gmail.com'),
        ):
            relogin = self.client.post(
                self.google_auth_url,
                {'credential': 'valid.relogin.jwt'},
                format='json',
            )
        self.assertEqual(relogin.status_code, status.HTTP_200_OK)
        self.assertFalse(relogin.data['is_new_customer'])
        self.assertEqual(relogin.data['customer']['id'], existing_cust.id)

    def test_scenario_d_already_linked_elsewhere_and_race_integrity_safety(self):
        from django.db import IntegrityError
        from customers.models import CustomerGoogleIdentity

        cust_a, _ = Customer.get_or_create_for_email('alpha@gmail.com')
        cust_b, _ = Customer.get_or_create_for_email('beta@gmail.com')
        CustomerGoogleIdentity.objects.create(
            customer=cust_a,
            provider=CustomerGoogleIdentity.Provider.GOOGLE,
            provider_subject='sub-locked-alpha',
            email_at_linking='alpha@gmail.com',
        )

        # Even if cust_b is authenticated and somehow tries to attach alpha's sub -> safely blocked (409)
        self.client.force_authenticate(user=cust_b.user)
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='sub-locked-alpha', email='beta@gmail.com'),
        ):
            res = self.client.post(
                self.google_link_url,
                {'credential': 'valid.token'},
                format='json',
            )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            CustomerGoogleIdentity.objects.get(provider_subject='sub-locked-alpha').customer_id,
            cust_a.id,
        )

        # Simulated DB race IntegrityError handled without exposing raw SQL exceptions
        self.client.force_authenticate(user=None)
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='race-sub-9', email='race@gmail.com'),
        ):
            with patch('customers.google_auth._create_google_customer', side_effect=IntegrityError('duplicate key value violates unique constraint')):
                race_res = self.client.post(
                    self.google_auth_url,
                    {'credential': 'valid.race.jwt'},
                    format='json',
                )
        self.assertEqual(race_res.status_code, status.HTTP_409_CONFLICT)
        self.assertNotIn('duplicate key value', race_res.data['detail'])

    def test_csrf_rejection_session_rotation_rate_limiting_and_no_token_logging(self):
        # 1. CSRF enforcement on BOTH Google login and Google link endpoints
        csrf_client = APIClient(enforce_csrf_checks=True)
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='csrf-sub-1', email='csrfgoogle@gmail.com'),
        ):
            missing_csrf = csrf_client.post(
                self.google_auth_url,
                {'credential': 'secret.raw.jwt.never.log'},
                format='json',
            )
            self.assertEqual(missing_csrf.status_code, status.HTTP_403_FORBIDDEN)

            # Seed anonymous session first to verify session_key rotates cleanly on Google Sign-In
            csrf_res = csrf_client.get(self.csrf_url)
            csrf_token = csrf_res.data['csrfToken']
            old_session = csrf_client.session.session_key

            ok_login = csrf_client.post(
                self.google_auth_url,
                {'credential': 'secret.raw.jwt.never.log'},
                format='json',
                HTTP_X_CSRFTOKEN=csrf_token,
            )
            self.assertEqual(ok_login.status_code, status.HTTP_200_OK)
            new_session = csrf_client.session.session_key
            self.assertTrue(new_session)
            if old_session:
                self.assertNotEqual(old_session, new_session)

            # Authenticated link endpoint rejects missing CSRF (403)
            missing_link_csrf = csrf_client.post(
                self.google_link_url,
                {'credential': 'secret.raw.jwt.never.log'},
                format='json',
            )
            self.assertEqual(missing_link_csrf.status_code, status.HTTP_403_FORBIDDEN)

        # 2. Raw Google JWT never appears in logs on failures
        sensitive_jwt = 'eyJhbGciOiJSUzI1NiJ9.SENSITIVE_JWT_PAYLOAD.SIGN123'
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            side_effect=ValueError('Bad token signature'),
        ):
            with self.assertLogs('customers.google_auth', level='WARNING') as captured_logs:
                self.client.post(self.google_auth_url, {'credential': sensitive_jwt}, format='json')
        self.assertNotIn(sensitive_jwt, '\n'.join(captured_logs.output))

        # 3. Rate limiting on both Google auth and Google link endpoints
        from django.conf import settings as dj_settings
        from customers.security import GoogleAuthRateThrottle, GoogleLinkRateThrottle

        self.assertIn('google_auth', dj_settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'])
        self.assertIn('google_link', dj_settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'])

        cache.clear()
        with patch.object(GoogleAuthRateThrottle, 'get_rate', return_value='2/minute'):
            with patch(
                'customers.google_auth.google_id_token.verify_oauth2_token',
                side_effect=ValueError('bad'),
            ):
                self.assertEqual(
                    self.client.post(self.google_auth_url, {'credential': 't1'}, format='json').status_code,
                    status.HTTP_401_UNAUTHORIZED,
                )
                self.assertEqual(
                    self.client.post(self.google_auth_url, {'credential': 't2'}, format='json').status_code,
                    status.HTTP_401_UNAUTHORIZED,
                )
                throttled = self.client.post(self.google_auth_url, {'credential': 't3'}, format='json')
                self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        cust_throttle, _ = Customer.get_or_create_for_email('linkthrottle@gmail.com')
        self.client.force_authenticate(user=cust_throttle.user)
        cache.clear()
        with patch.object(GoogleLinkRateThrottle, 'get_rate', return_value='1/minute'):
            with patch(
                'customers.google_auth.google_id_token.verify_oauth2_token',
                side_effect=ValueError('bad'),
            ):
                self.assertEqual(
                    self.client.post(self.google_link_url, {'credential': 'l1'}, format='json').status_code,
                    status.HTTP_401_UNAUTHORIZED,
                )
                link_throttled = self.client.post(self.google_link_url, {'credential': 'l2'}, format='json')
                self.assertEqual(link_throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.client.force_authenticate(user=None)
        cache.clear()

    def test_unverified_customer_email_record_cannot_link_google_or_receive_verified_repair_emails(self):
        from django.contrib.auth import get_user_model
        from repairs.notifications import get_verified_customer_email

        user = get_user_model().objects.create_user(username='manual_unv', email='manual@gmail.com')
        cust = Customer.objects.create(user=user, email='manual@gmail.com', is_email_verified=False, is_active=True)

        class _MockAppt:
            customer = cust

        self.assertEqual(get_verified_customer_email(_MockAppt()), '')

        self.client.force_authenticate(user=user)
        with patch(
            'customers.google_auth.google_id_token.verify_oauth2_token',
            return_value=self._valid_claims(sub='unv-sub-1', email='manual@gmail.com'),
        ):
            res = self.client.post(self.google_link_url, {'credential': 'valid.jwt'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'verified_email_required')
