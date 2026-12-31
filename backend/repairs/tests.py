import io
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo
from PIL import Image
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models import ProtectedError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase, APITransactionTestCase
from customers.email_otp import InMemoryEmailOTPProvider
from customers.models import Customer
from .admin import (
    DeviceBrandAdmin,
    DeviceModelAdmin,
    GeneralRepairPriceAdmin,
    ModelRepairPriceAdmin,
    RepairAppointmentAdmin,
    RepairAppointmentAdminForm,
    RepairCategoryAdmin,
    RepairClosedDateAdmin,
    RepairNotificationLogAdmin,
    RepairScheduleConfigAdmin,
    RepairWeeklyHoursAdmin,
    confirm_selected_appointments,
    complete_selected_appointments,
    retry_appointment_notifications_action,
)
from .booking_services import (
    create_repair_appointment,
    transition_appointment_status,
)
from .models import (
    DeviceBrand,
    DeviceModel,
    DeviceType,
    GeneralRepairPrice,
    ModelRepairPrice,
    PartQuality,
    RepairAppointment,
    RepairCategory,
    RepairClosedDate,
    RepairNotificationLog,
    RepairPriceType,
    RepairScheduleConfig,
    RepairTimeSlot,
    RepairWeeklyHours,
)
from .notifications import (
    STALE_SENDING_LOCK_MINUTES,
    retry_failed_repair_notifications,
)
from .security import (
    RepairAppointmentCancelRateThrottle,
    RepairAppointmentCreateRateThrottle,
)
from .services import (
    PRICE_TYPE_NOT_CONFIGURED,
    PRICING_SOURCE_CATEGORY_GENERAL,
    PRICING_SOURCE_DEVICE_TYPE_GENERAL,
    PRICING_SOURCE_MODEL_SPECIFIC,
    PRICING_SOURCE_NONE,
    get_resolved_services_for_model,
    resolve_repair_price_for_model,
)


def _make_png_bytes(*, width=16, height=16, color=(15, 92, 77)):
    buf = io.BytesIO()
    Image.new('RGB', (width, height), color).save(buf, format='PNG')
    return buf.getvalue()


class RepairCatalogueModelsTests(TestCase):
    def setUp(self):
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(
            MEDIA_ROOT=self._temp_media.name,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        self._media_override.enable()

    def tearDown(self):
        self._media_override.disable()
        self._temp_media.cleanup()
        super().tearDown()

    # ------------------------------------------------------------------
    # DEVICE BRAND TESTS
    # ------------------------------------------------------------------
    def test_device_brand_creation_ordering_active_flag_and_uniqueness(self):
        b2 = DeviceBrand.objects.create(name='Samsung', slug='samsung', display_order=2)
        b1 = DeviceBrand.objects.create(name='Apple', slug='apple', display_order=1)
        b3 = DeviceBrand.objects.create(name='OnePlus', is_active=False, display_order=1)

        self.assertEqual(b3.slug, 'oneplus')
        self.assertEqual(list(DeviceBrand.objects.all()), [b1, b3, b2])
        self.assertEqual(list(DeviceBrand.objects.filter(is_active=True)), [b1, b2])

        # Duplicate name (exact & case-insensitive) rejected at model clean and DB constraint levels
        with self.assertRaises(ValidationError):
            DeviceBrand(name='apple', slug='apple-alt').full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeviceBrand.objects.create(name='APPLE', slug='apple-upper')

        # Duplicate slug rejected
        with self.assertRaises(ValidationError):
            DeviceBrand(name='Apple India', slug='apple').full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeviceBrand.objects.create(name='Apple Alternate', slug='APPLE')

    def test_device_brand_image_validation_accepts_valid_png_and_rejects_bad_uploads(self):
        good_logo = SimpleUploadedFile(
            'brand-logo.png',
            _make_png_bytes(),
            content_type='image/png',
        )
        brand = DeviceBrand(name='Google', slug='google', logo=good_logo)
        brand.full_clean()
        brand.save()
        self.assertTrue(bool(brand.logo.name))
        # Re-cleaning committed record without changing logo remains valid
        brand.description = 'Pixel repair catalogue'
        brand.full_clean()

        # Unsupported extension (SVG)
        bad_ext = SimpleUploadedFile('evil.svg', b'<svg></svg>', content_type='image/svg+xml')
        with self.assertRaises(ValidationError):
            DeviceBrand(name='Motorola', logo=bad_ext).full_clean()

        # Spoofed PNG extension containing plain text fails Pillow verification
        spoofed = SimpleUploadedFile('fake.png', b'not a real png image', content_type='image/png')
        with self.assertRaises(ValidationError):
            DeviceBrand(name='Realme', logo=spoofed).full_clean()

        # Oversized file (> 2 MB) rejected
        oversized = SimpleUploadedFile(
            'huge.png',
            b'\x89PNG\r\n\x1a\n' + (b'0' * (2 * 1024 * 1024 + 64)),
            content_type='image/png',
        )
        with self.assertRaises(ValidationError):
            DeviceBrand(name='Vivo', logo=oversized).full_clean()

    # ------------------------------------------------------------------
    # DEVICE MODEL TESTS
    # ------------------------------------------------------------------
    def test_device_model_brand_relationship_unique_within_brand_and_device_type(self):
        apple = DeviceBrand.objects.create(name='Apple', slug='apple', display_order=1)
        samsung = DeviceBrand.objects.create(name='Samsung', slug='samsung', display_order=2)

        m_apple = DeviceModel.objects.create(
            brand=apple,
            name='Pro Tab',
            device_type=DeviceType.TABLET,
            release_year=2024,
        )
        # Different brand MAY have the same model name and receives a distinct auto-slug
        m_samsung = DeviceModel.objects.create(
            brand=samsung,
            name='Pro Tab',
            device_type=DeviceType.TABLET,
            release_year=2025,
        )
        self.assertEqual(m_apple.slug, 'apple-pro-tab')
        self.assertEqual(m_samsung.slug, 'samsung-pro-tab')

        # Duplicate model name within the same brand (case-insensitive) must fail
        with self.assertRaises(ValidationError):
            DeviceModel(
                brand=apple,
                name='pro tab',
                device_type=DeviceType.TABLET,
            ).full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeviceModel.objects.create(
                    brand=apple,
                    name='PRO TAB',
                    slug='apple-pro-tab-dup',
                    device_type=DeviceType.TABLET,
                )

        # Invalid device type fails clean validation
        with self.assertRaises(ValidationError):
            DeviceModel(
                brand=apple,
                name='Watch Series',
                device_type='smartwatch_invalid',
            ).full_clean()

        # Brand deletion is protected when DeviceModel rows depend on it
        with self.assertRaises(ProtectedError):
            apple.delete()

    # ------------------------------------------------------------------
    # REPAIR CATEGORY TESTS
    # ------------------------------------------------------------------
    def test_repair_category_creation_slug_uniqueness_and_active_behaviour(self):
        c1 = RepairCategory.objects.create(
            name='Display Replacement',
            slug='display-replacement',
            icon='display',
            display_order=1,
        )
        c2 = RepairCategory.objects.create(
            name='Battery Replacement',
            icon='battery',
            is_active=False,
            display_order=2,
        )
        self.assertEqual(c2.slug, 'battery-replacement')
        self.assertEqual(list(RepairCategory.objects.filter(is_active=True)), [c1])

        with self.assertRaises(ValidationError):
            RepairCategory(name='Other', slug='display-replacement').full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RepairCategory.objects.create(
                    name='Screen Swap',
                    slug='display-replacement',
                )
        with self.assertRaises(ValidationError):
            RepairCategory(name='display replacement').full_clean()

    # ------------------------------------------------------------------
    # GENERAL REPAIR PRICING TESTS
    # ------------------------------------------------------------------
    def test_general_repair_price_validation_rules(self):
        category = RepairCategory.objects.create(name='Charging Port Repair')
        inspection_cat = RepairCategory.objects.create(name='Water Damage Inspection')

        # Valid Fixed & Starting From
        fixed = GeneralRepairPrice(
            repair_category=category,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.FIXED,
            price=Decimal('1499.00'),
            estimated_duration_minutes=45,
            warranty_days=30,
            part_quality=PartQuality.COMPATIBLE,
        )
        fixed.full_clean()
        fixed.save()

        starting = GeneralRepairPrice(
            repair_category=category,
            device_type=DeviceType.TABLET,
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('1999.00'),
            estimated_duration_minutes=90,
            warranty_days=0,
        )
        starting.full_clean()
        starting.save()

        # Valid Inspection Required without numerical price
        inspection = GeneralRepairPrice(
            repair_category=inspection_cat,
            device_type='',
            price_type=RepairPriceType.INSPECTION_REQUIRED,
            price=None,
            estimated_duration_minutes=60,
        )
        inspection.full_clean()
        inspection.save()

        # Fixed / Starting From missing price -> invalid
        with self.assertRaises(ValidationError):
            GeneralRepairPrice(
                repair_category=category,
                device_type=DeviceType.LAPTOP,
                price_type=RepairPriceType.FIXED,
                price=None,
            ).full_clean()
        with self.assertRaises(ValidationError):
            GeneralRepairPrice(
                repair_category=category,
                device_type=DeviceType.LAPTOP,
                price_type=RepairPriceType.STARTING_FROM,
                price=None,
            ).full_clean()

        # Inspection Required with numerical price -> inconsistent configuration rejected
        with self.assertRaises(ValidationError):
            GeneralRepairPrice(
                repair_category=inspection_cat,
                device_type=DeviceType.SMARTPHONE,
                price_type=RepairPriceType.INSPECTION_REQUIRED,
                price=Decimal('500.00'),
            ).full_clean()

        # Negative price rejected at model & DB constraint levels
        with self.assertRaises(ValidationError):
            GeneralRepairPrice(
                repair_category=category,
                device_type=DeviceType.LAPTOP,
                price_type=RepairPriceType.FIXED,
                price=Decimal('-1.00'),
            ).full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GeneralRepairPrice.objects.create(
                    repair_category=category,
                    device_type=DeviceType.LAPTOP,
                    price_type=RepairPriceType.FIXED,
                    price=Decimal('-50.00'),
                )

        # Zero duration rejected; positive required
        with self.assertRaises(ValidationError):
            GeneralRepairPrice(
                repair_category=category,
                device_type=DeviceType.LAPTOP,
                price_type=RepairPriceType.FIXED,
                price=Decimal('1200.00'),
                estimated_duration_minutes=0,
            ).full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GeneralRepairPrice.objects.create(
                    repair_category=category,
                    device_type=DeviceType.LAPTOP,
                    price_type=RepairPriceType.FIXED,
                    price=Decimal('1200.00'),
                    estimated_duration_minutes=0,
                )

        # Negative warranty days rejected at DB constraint & model validation levels
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GeneralRepairPrice.objects.create(
                    repair_category=category,
                    device_type=DeviceType.LAPTOP,
                    price_type=RepairPriceType.FIXED,
                    price=Decimal('1200.00'),
                    warranty_days=-5,
                )

    # ------------------------------------------------------------------
    # MODEL-SPECIFIC REPAIR PRICING TESTS
    # ------------------------------------------------------------------
    def test_model_repair_price_uniqueness_validation_and_inactive_history(self):
        brand = DeviceBrand.objects.create(name='OnePlus', slug='oneplus')
        model = DeviceModel.objects.create(
            brand=brand,
            name='Nord 3',
            device_type=DeviceType.SMARTPHONE,
        )
        cat_display = RepairCategory.objects.create(name='Display Replacement')
        cat_water = RepairCategory.objects.create(name='Water Damage Inspection')

        # Active fixed price
        p1 = ModelRepairPrice(
            device_model=model,
            repair_category=cat_display,
            price_type=RepairPriceType.FIXED,
            price=Decimal('6499.00'),
            part_quality=PartQuality.ORIGINAL,
            estimated_duration_minutes=60,
            warranty_days=90,
            is_available=True,
        )
        p1.full_clean()
        p1.save()

        # Duplicate active (device_model, repair_category) rejected in clean & DB constraint
        with self.assertRaises(ValidationError):
            ModelRepairPrice(
                device_model=model,
                repair_category=cat_display,
                price_type=RepairPriceType.FIXED,
                price=Decimal('6200.00'),
                is_available=True,
            ).full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ModelRepairPrice.objects.create(
                    device_model=model,
                    repair_category=cat_display,
                    price_type=RepairPriceType.FIXED,
                    price=Decimal('6200.00'),
                    is_available=True,
                )

        # Inactive historical price records ARE allowed alongside an active record
        archived = ModelRepairPrice(
            device_model=model,
            repair_category=cat_display,
            price_type=RepairPriceType.FIXED,
            price=Decimal('6999.00'),
            is_available=False,
        )
        archived.full_clean()
        archived.save()
        self.assertFalse(archived.is_available)

        # Inspection-required model price works without numerical amount
        water_price = ModelRepairPrice(
            device_model=model,
            repair_category=cat_water,
            price_type=RepairPriceType.INSPECTION_REQUIRED,
            price=None,
            estimated_duration_minutes=45,
        )
        water_price.full_clean()
        water_price.save()

        # PROTECT blocks deleting model or category while pricing rows exist
        with self.assertRaises(ProtectedError):
            model.delete()
        with self.assertRaises(ProtectedError):
            cat_display.delete()


class RepairCatalogueAdminTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='repairs_admin',
            email='repairsadmin@isramobiles.test',
            password='strong_test_password_123',
        )
        self.brand = DeviceBrand.objects.create(name='Samsung', slug='samsung', display_order=1)
        self.device_model = DeviceModel.objects.create(
            brand=self.brand,
            name='Galaxy S23',
            device_type=DeviceType.SMARTPHONE,
        )
        self.category = RepairCategory.objects.create(
            name='Battery Replacement',
            slug='battery-replacement',
            display_order=1,
        )

    def test_all_five_repair_models_are_registered_with_expected_admin_config(self):
        expected = {
            DeviceBrand: DeviceBrandAdmin,
            DeviceModel: DeviceModelAdmin,
            RepairCategory: RepairCategoryAdmin,
            GeneralRepairPrice: GeneralRepairPriceAdmin,
            ModelRepairPrice: ModelRepairPriceAdmin,
        }
        for model_cls, admin_cls in expected.items():
            self.assertIn(model_cls, admin.site._registry)
            registered = admin.site._registry[model_cls]
            self.assertIsInstance(registered, admin_cls)

        self.assertEqual(DeviceBrandAdmin.search_fields, ('name', 'slug', 'description'))
        self.assertIn('is_active', DeviceBrandAdmin.list_filter)
        self.assertEqual(DeviceModelAdmin.search_fields, ('name', 'slug', 'brand__name'))
        self.assertEqual(DeviceModelAdmin.list_filter, ('brand', 'device_type', 'is_active'))
        self.assertEqual(DeviceModelAdmin.autocomplete_fields, ('brand',))
        self.assertEqual(
            ModelRepairPriceAdmin.autocomplete_fields,
            ('device_model', 'repair_category'),
        )
        self.assertEqual(
            GeneralRepairPriceAdmin.autocomplete_fields,
            ('repair_category',),
        )

    def test_admin_pages_load_and_enforce_duplicate_and_price_validation(self):
        self.client.force_login(self.admin_user)

        for url_name in (
            'admin:repairs_devicebrand_changelist',
            'admin:repairs_devicemodel_changelist',
            'admin:repairs_repaircategory_changelist',
            'admin:repairs_generalrepairprice_changelist',
            'admin:repairs_modelrepairprice_changelist',
        ):
            res = self.client.get(reverse(url_name))
            self.assertEqual(res.status_code, 200, url_name)

        # Create active ModelRepairPrice via Admin add view
        add_url = reverse('admin:repairs_modelrepairprice_add')
        create_res = self.client.post(
            add_url,
            {
                'device_model': self.device_model.pk,
                'repair_category': self.category.pk,
                'price_type': RepairPriceType.FIXED,
                'price': '2499.00',
                'part_quality': PartQuality.ORIGINAL,
                'estimated_duration_minutes': 45,
                'warranty_days': 90,
                'description': 'Genuine replacement cell.',
                'is_available': 'on',
            },
        )
        self.assertEqual(create_res.status_code, 302)
        self.assertEqual(ModelRepairPrice.objects.count(), 1)

        # Duplicate active combination via Admin is blocked with form validation error (HTTP 200 re-render)
        dup_res = self.client.post(
            add_url,
            {
                'device_model': self.device_model.pk,
                'repair_category': self.category.pk,
                'price_type': RepairPriceType.FIXED,
                'price': '2300.00',
                'part_quality': PartQuality.COMPATIBLE,
                'is_available': 'on',
            },
        )
        self.assertEqual(dup_res.status_code, 200)
        self.assertEqual(ModelRepairPrice.objects.count(), 1)


class PricingResolutionServiceTests(TestCase):
    def setUp(self):
        self.brand = DeviceBrand.objects.create(name='Apple', slug='apple', display_order=1)
        self.inactive_brand = DeviceBrand.objects.create(
            name='Legacy Brand',
            slug='legacy-brand',
            is_active=False,
        )
        self.iphone = DeviceModel.objects.create(
            brand=self.brand,
            name='iPhone 14',
            slug='apple-iphone-14',
            device_type=DeviceType.SMARTPHONE,
        )
        self.ipad = DeviceModel.objects.create(
            brand=self.brand,
            name='iPad Air',
            slug='apple-ipad-air',
            device_type=DeviceType.TABLET,
        )
        self.inactive_model = DeviceModel.objects.create(
            brand=self.brand,
            name='iPhone 6',
            slug='apple-iphone-6',
            device_type=DeviceType.SMARTPHONE,
            is_active=False,
        )
        self.cat_display = RepairCategory.objects.create(
            name='Display Replacement',
            slug='display-replacement',
            display_order=1,
        )
        self.cat_battery = RepairCategory.objects.create(
            name='Battery Replacement',
            slug='battery-replacement',
            display_order=2,
        )
        self.cat_water = RepairCategory.objects.create(
            name='Water Damage Inspection',
            slug='water-damage-inspection',
            display_order=3,
        )
        self.cat_board = RepairCategory.objects.create(
            name='Motherboard Repair',
            slug='motherboard-repair',
            display_order=4,
        )
        self.cat_inactive = RepairCategory.objects.create(
            name='Archived Service',
            slug='archived-service',
            is_active=False,
        )

    def test_four_tier_pricing_priority_fallbacks_and_edge_cases(self):
        # General fallback layers for Display Replacement
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_display,
            device_type='',
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('1999.00'),
            warranty_days=30,
            part_quality=PartQuality.COMPATIBLE,
            is_available=True,
        )
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_display,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('2999.00'),
            warranty_days=60,
            part_quality=PartQuality.COMPATIBLE,
            is_available=True,
        )

        # Priority 1: Model-specific fixed price overrides general prices
        ModelRepairPrice.objects.create(
            device_model=self.iphone,
            repair_category=self.cat_display,
            price_type=RepairPriceType.FIXED,
            price=Decimal('12499.00'),
            estimated_duration_minutes=60,
            warranty_days=180,
            part_quality=PartQuality.ORIGINAL,
            is_available=True,
        )
        r_fixed = resolve_repair_price_for_model(self.iphone, self.cat_display)
        self.assertEqual(r_fixed['price_type'], RepairPriceType.FIXED)
        self.assertEqual(r_fixed['price'], '12499.00')
        self.assertEqual(r_fixed['price_label'], '₹12,499')
        self.assertEqual(r_fixed['pricing_source'], PRICING_SOURCE_MODEL_SPECIFIC)
        self.assertEqual(r_fixed['warranty_days'], 180)
        self.assertEqual(r_fixed['part_quality'], PartQuality.ORIGINAL)
        self.assertTrue(r_fixed['is_available'])

        # Priority 1: Model-specific inspection_required overrides general numerical price
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_water,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('799.00'),
            is_available=True,
        )
        ModelRepairPrice.objects.create(
            device_model=self.iphone,
            repair_category=self.cat_water,
            price_type=RepairPriceType.INSPECTION_REQUIRED,
            price=None,
            estimated_duration_minutes=90,
            is_available=True,
        )
        r_insp = resolve_repair_price_for_model(self.iphone, self.cat_water)
        self.assertEqual(r_insp['price_type'], RepairPriceType.INSPECTION_REQUIRED)
        self.assertIsNone(r_insp['price'])
        self.assertIn('Inspection required', r_insp['price_label'])
        self.assertEqual(r_insp['pricing_source'], PRICING_SOURCE_MODEL_SPECIFIC)
        self.assertIsNone(r_insp['part_quality'])
        self.assertIsNone(r_insp['warranty_days'])

        # Priority 1 unavailable model-specific record MUST fall back cleanly to Priority 2 (device_type_general)
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_battery,
            device_type='',
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('999.00'),
            is_available=True,
        )
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_battery,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('1499.00'),
            part_quality=PartQuality.REFURBISHED,
            is_available=True,
        )
        ModelRepairPrice.objects.create(
            device_model=self.iphone,
            repair_category=self.cat_battery,
            price_type=RepairPriceType.FIXED,
            price=Decimal('3999.00'),
            is_available=False,
        )
        r_dt = resolve_repair_price_for_model(self.iphone, self.cat_battery)
        self.assertEqual(r_dt['pricing_source'], PRICING_SOURCE_DEVICE_TYPE_GENERAL)
        self.assertEqual(r_dt['price_type'], RepairPriceType.STARTING_FROM)
        self.assertEqual(r_dt['price'], '1499.00')
        self.assertEqual(r_dt['price_label'], 'Starting from ₹1,499')
        self.assertEqual(r_dt['part_quality'], PartQuality.REFURBISHED)

        # Priority 3: Tablet model with no device_type general record uses category_general
        r_cat_gen = resolve_repair_price_for_model(self.ipad, self.cat_battery)
        self.assertEqual(r_cat_gen['pricing_source'], PRICING_SOURCE_CATEGORY_GENERAL)
        self.assertEqual(r_cat_gen['price'], '999.00')
        self.assertIsNone(r_cat_gen['part_quality'])

        # Unavailable general pricing is ignored -> falls back to not_configured
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_board,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.FIXED,
            price=Decimal('5000.00'),
            is_available=False,
        )
        r_none = resolve_repair_price_for_model(self.iphone, self.cat_board)
        self.assertEqual(r_none['price_type'], PRICE_TYPE_NOT_CONFIGURED)
        self.assertIsNone(r_none['price'])
        self.assertEqual(r_none['pricing_source'], PRICING_SOURCE_NONE)
        self.assertFalse(r_none['is_available'])
        self.assertIsNone(r_none['warranty_days'])
        self.assertIsNone(r_none['part_quality'])

        # Inactive models or categories never resolve pricing
        r_inactive_cat = resolve_repair_price_for_model(self.iphone, self.cat_inactive)
        self.assertFalse(r_inactive_cat['is_available'])
        r_inactive_mod = resolve_repair_price_for_model(self.inactive_model, self.cat_display)
        self.assertFalse(r_inactive_mod['is_available'])
        self.assertEqual(get_resolved_services_for_model(self.inactive_model), [])


class RepairCataloguePublicAPITests(APITestCase):
    def setUp(self):
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(
            MEDIA_ROOT=self._temp_media.name,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        self._media_override.enable()

        self.customer, _ = Customer.get_or_create_for_email('repairbuyer@gmail.com')

        self.brand_apple = DeviceBrand.objects.create(
            name='Apple',
            slug='apple',
            description='Apple repairs',
            logo=SimpleUploadedFile('apple.png', _make_png_bytes(), content_type='image/png'),
            display_order=1,
            is_active=True,
        )
        self.brand_samsung = DeviceBrand.objects.create(
            name='Samsung',
            slug='samsung',
            display_order=2,
            is_active=True,
        )
        self.brand_inactive = DeviceBrand.objects.create(
            name='Hidden Brand',
            slug='hidden-brand',
            display_order=3,
            is_active=False,
        )

        self.iphone14 = DeviceModel.objects.create(
            brand=self.brand_apple,
            name='iPhone 14',
            slug='apple-iphone-14',
            device_type=DeviceType.SMARTPHONE,
            release_year=2022,
            image=SimpleUploadedFile('ip14.png', _make_png_bytes(), content_type='image/png'),
            display_order=1,
            is_active=True,
        )
        self.ipad = DeviceModel.objects.create(
            brand=self.brand_apple,
            name='iPad Pro',
            slug='apple-ipad-pro',
            device_type=DeviceType.TABLET,
            display_order=2,
            is_active=True,
        )
        self.iphone_inactive = DeviceModel.objects.create(
            brand=self.brand_apple,
            name='iPhone 5s',
            slug='apple-iphone-5s',
            device_type=DeviceType.SMARTPHONE,
            is_active=False,
        )
        self.galaxy_s23 = DeviceModel.objects.create(
            brand=self.brand_samsung,
            name='Galaxy S23',
            slug='samsung-galaxy-s23',
            device_type=DeviceType.SMARTPHONE,
            is_active=True,
        )
        self.hidden_brand_model = DeviceModel.objects.create(
            brand=self.brand_inactive,
            name='Hidden Phone',
            slug='hidden-phone',
            device_type=DeviceType.SMARTPHONE,
            is_active=True,
        )

        self.cat_display = RepairCategory.objects.create(
            name='Display Replacement',
            slug='display-replacement',
            description='OLED and LCD assembly repair.',
            icon='display',
            display_order=1,
            is_active=True,
        )
        self.cat_battery = RepairCategory.objects.create(
            name='Battery Replacement',
            slug='battery-replacement',
            icon='battery',
            display_order=2,
            is_active=True,
        )
        self.cat_water = RepairCategory.objects.create(
            name='Water Damage Inspection',
            slug='water-damage-inspection',
            icon='water',
            display_order=3,
            is_active=True,
        )
        self.cat_board = RepairCategory.objects.create(
            name='Motherboard Repair',
            slug='motherboard-repair',
            display_order=4,
            is_active=True,
        )
        self.cat_inactive = RepairCategory.objects.create(
            name='Discontinued Service',
            slug='discontinued-service',
            display_order=5,
            is_active=False,
        )

        # Pricing entries covering all priority tiers
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_display,
            device_type='',
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('1999.00'),
            is_available=True,
        )
        ModelRepairPrice.objects.create(
            device_model=self.iphone14,
            repair_category=self.cat_display,
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('8499.00'),
            estimated_duration_minutes=60,
            warranty_days=90,
            part_quality=PartQuality.ORIGINAL,
            description='OEM OLED panel with calibration.',
            is_available=True,
        )
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_battery,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.FIXED,
            price=Decimal('1799.00'),
            estimated_duration_minutes=40,
            warranty_days=30,
            part_quality=PartQuality.COMPATIBLE,
            is_available=True,
        )
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_water,
            device_type='',
            price_type=RepairPriceType.INSPECTION_REQUIRED,
            price=None,
            estimated_duration_minutes=120,
            is_available=True,
        )
        ModelRepairPrice.objects.create(
            device_model=self.iphone14,
            repair_category=self.cat_inactive,
            price_type=RepairPriceType.FIXED,
            price=Decimal('999.00'),
            is_available=True,
        )

    def tearDown(self):
        self._media_override.disable()
        self._temp_media.cleanup()
        super().tearDown()

    def test_public_endpoints_accessible_anonymously_and_authenticated_and_read_only(self):
        urls = [
            reverse('repair-brand-list'),
            reverse('repair-brand-model-list', kwargs={'brand_slug': 'apple'}),
            reverse('repair-category-list'),
            reverse('repair-model-services', kwargs={'model_slug': 'apple-iphone-14'}),
        ]

        # Anonymous reads work
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, status.HTTP_200_OK, url)

        # Authenticated customer reads also work
        self.client.force_authenticate(user=self.customer.user)
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, status.HTTP_200_OK, url)

        # All write operations remain blocked (405 Method Not Allowed)
        self.client.force_authenticate(user=None)
        for url in urls:
            for method in ('post', 'put', 'patch', 'delete'):
                res = getattr(self.client, method)(url, {'name': 'Tamper'}, format='json')
                self.assertEqual(res.status_code, status.HTTP_405_METHOD_NOT_ALLOWED, (url, method))

    def test_brands_models_and_categories_filtering_and_error_responses(self):
        brands_res = self.client.get(reverse('repair-brand-list'))
        self.assertEqual(brands_res.status_code, status.HTTP_200_OK)
        brand_slugs = [item['slug'] for item in brands_res.data]
        self.assertEqual(brand_slugs, ['apple', 'samsung'])
        self.assertTrue(brands_res.data[0]['logo_url'].endswith('.png'))
        self.assertEqual(brands_res.data[1]['logo_url'], '')

        # Active models strictly scoped to requested brand
        models_res = self.client.get(
            reverse('repair-brand-model-list', kwargs={'brand_slug': 'apple'})
        )
        self.assertEqual(models_res.status_code, status.HTTP_200_OK)
        model_slugs = [item['slug'] for item in models_res.data]
        self.assertEqual(model_slugs, ['apple-iphone-14', 'apple-ipad-pro'])
        self.assertNotIn('samsung-galaxy-s23', model_slugs)
        self.assertNotIn('apple-iphone-5s', model_slugs)

        # Optional device_type filter validated cleanly
        tablet_res = self.client.get(
            reverse('repair-brand-model-list', kwargs={'brand_slug': 'apple'})
            + '?device_type=tablet'
        )
        self.assertEqual(tablet_res.status_code, status.HTTP_200_OK)
        self.assertEqual([m['slug'] for m in tablet_res.data], ['apple-ipad-pro'])

        bad_filter = self.client.get(
            reverse('repair-brand-model-list', kwargs={'brand_slug': 'apple'})
            + '?device_type=smartwatch'
        )
        self.assertEqual(bad_filter.status_code, status.HTTP_400_BAD_REQUEST)

        # Unknown / inactive brands return 404
        self.assertEqual(
            self.client.get(
                reverse('repair-brand-model-list', kwargs={'brand_slug': 'hidden-brand'})
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(
                reverse('repair-brand-model-list', kwargs={'brand_slug': 'does-not-exist'})
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Categories exclude inactive rows
        cat_res = self.client.get(reverse('repair-category-list'))
        self.assertEqual(cat_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [c['slug'] for c in cat_res.data],
            [
                'display-replacement',
                'battery-replacement',
                'water-damage-inspection',
                'motherboard-repair',
            ],
        )

    def test_model_services_endpoint_resolves_all_tiers_efficiently_and_handles_404s(self):
        url = reverse('repair-model-services', kwargs={'model_slug': 'apple-iphone-14'})

        # Constant 4 SQL queries regardless of number of categories / prices (no N+1)
        with self.assertNumQueries(4):
            res = self.client.get(url)

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['brand']['slug'], 'apple')
        self.assertEqual(res.data['device_model']['slug'], 'apple-iphone-14')

        by_slug = {item['repair_category_slug']: item for item in res.data['services']}
        self.assertNotIn('discontinued-service', by_slug)

        # Model-specific starting price
        display = by_slug['display-replacement']
        self.assertEqual(display['price_type'], RepairPriceType.STARTING_FROM)
        self.assertEqual(display['price'], '8499.00')
        self.assertEqual(display['price_label'], 'Starting from ₹8,499')
        self.assertEqual(display['pricing_source'], PRICING_SOURCE_MODEL_SPECIFIC)
        self.assertEqual(display['part_quality'], PartQuality.ORIGINAL)
        self.assertEqual(display['warranty_days'], 90)
        self.assertTrue(display['is_available'])

        # Device-type general fixed price
        battery = by_slug['battery-replacement']
        self.assertEqual(battery['price_type'], RepairPriceType.FIXED)
        self.assertEqual(battery['price'], '1799.00')
        self.assertEqual(battery['price_label'], '₹1,799')
        self.assertEqual(battery['pricing_source'], PRICING_SOURCE_DEVICE_TYPE_GENERAL)
        self.assertEqual(battery['part_quality'], PartQuality.COMPATIBLE)
        self.assertEqual(battery['warranty_days'], 30)

        # Category-general inspection required -> price MUST be null
        water = by_slug['water-damage-inspection']
        self.assertEqual(water['price_type'], RepairPriceType.INSPECTION_REQUIRED)
        self.assertIsNone(water['price'])
        self.assertEqual(water['pricing_source'], PRICING_SOURCE_CATEGORY_GENERAL)
        self.assertTrue(water['is_available'])
        self.assertIsNone(water['part_quality'])
        self.assertIsNone(water['warranty_days'])

        # Not configured -> price MUST be null, is_available False
        board = by_slug['motherboard-repair']
        self.assertEqual(board['price_type'], PRICE_TYPE_NOT_CONFIGURED)
        self.assertIsNone(board['price'])
        self.assertEqual(board['pricing_source'], PRICING_SOURCE_NONE)
        self.assertFalse(board['is_available'])

        # Unknown model, inactive model, or active model of inactive brand -> 404
        for bad_slug in ('nonexistent-model', 'apple-iphone-5s', 'hidden-phone'):
            bad_res = self.client.get(
                reverse('repair-model-services', kwargs={'model_slug': bad_slug})
            )
            self.assertEqual(bad_res.status_code, status.HTTP_404_NOT_FOUND, bad_slug)


def _setup_appointment_catalogue_and_schedule(*, duration=30, capacity=2, target_date=None):
    brand = DeviceBrand.objects.create(name='Apple', slug='apple')
    model = DeviceModel.objects.create(
        brand=brand,
        name='iPhone 15',
        slug='apple-iphone-15',
        device_type=DeviceType.SMARTPHONE,
    )
    inactive_model = DeviceModel.objects.create(
        brand=brand,
        name='iPhone 7',
        slug='apple-iphone-7',
        device_type=DeviceType.SMARTPHONE,
        is_active=False,
    )
    cat_display = RepairCategory.objects.create(name='Display Replacement', slug='display-replacement')
    cat_water = RepairCategory.objects.create(name='Water Damage Inspection', slug='water-damage-inspection')
    cat_inactive = RepairCategory.objects.create(
        name='Legacy Service',
        slug='legacy-service',
        is_active=False,
    )

    model_price = ModelRepairPrice.objects.create(
        device_model=model,
        repair_category=cat_display,
        price_type=RepairPriceType.FIXED,
        price=Decimal('9499.00'),
        estimated_duration_minutes=60,
        warranty_days=90,
        part_quality=PartQuality.ORIGINAL,
        description='OEM calibrated OLED assembly.',
        is_available=True,
    )
    GeneralRepairPrice.objects.create(
        repair_category=cat_water,
        device_type='',
        price_type=RepairPriceType.INSPECTION_REQUIRED,
        price=None,
        description='Diagnostic check required.',
        is_available=True,
    )

    config = RepairScheduleConfig.objects.create(
        label='Shop Hours',
        slot_duration_minutes=duration,
        max_bookings_per_slot=capacity,
        booking_window_days=30,
        is_active=True,
    )

    if target_date is None:
        ist_today = datetime.now(ZoneInfo('Asia/Kolkata')).date()
        target_date = ist_today + timedelta(days=1)

    for weekday_idx in range(7):
        RepairWeeklyHours.objects.create(
            weekday=weekday_idx,
            is_open=(weekday_idx == target_date.weekday()),
            opening_time=time(10, 0) if weekday_idx == target_date.weekday() else None,
            closing_time=time(12, 0) if weekday_idx == target_date.weekday() else None,
        )

    return {
        'brand': brand,
        'model': model,
        'inactive_model': inactive_model,
        'cat_display': cat_display,
        'cat_water': cat_water,
        'cat_inactive': cat_inactive,
        'model_price': model_price,
        'config': config,
        'target_date': target_date,
    }


class RepairAppointmentModelsAndAdminTests(TestCase):
    def test_schedule_validation_constraints_and_appointment_snapshots(self):
        data = _setup_appointment_catalogue_and_schedule()
        customer, _ = Customer.get_or_create_for_email('apptmodel@gmail.com')

        # Active schedule config rejects zero duration / zero capacity
        with self.assertRaises(ValidationError):
            RepairScheduleConfig(
                label='Bad',
                slot_duration_minutes=0,
                max_bookings_per_slot=1,
            ).full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RepairScheduleConfig.objects.create(
                    label='Bad DB',
                    slot_duration_minutes=30,
                    max_bookings_per_slot=0,
                    is_active=False,
                )

        # Open weekday must have closing_time > opening_time; disabled weekday accepts nulls
        closed_day = RepairWeeklyHours.objects.get(weekday=(data['target_date'].weekday() + 1) % 7)
        self.assertFalse(closed_day.is_open)
        closed_day.is_open = True
        closed_day.opening_time = time(18, 0)
        closed_day.closing_time = time(10, 0)
        with self.assertRaises(ValidationError):
            closed_day.full_clean()

        # Appointment stores auto reference and price snapshot safely
        appt = RepairAppointment.objects.create(
            customer=customer,
            device_model=data['model'],
            repair_category=data['cat_display'],
            appointment_date=data['target_date'],
            start_time=time(10, 0),
            end_time=time(10, 30),
            price_type=RepairAppointment.AppointmentPriceType.FIXED,
            quoted_price=Decimal('9499.00'),
            pricing_source=RepairAppointment.AppointmentPricingSource.MODEL_SPECIFIC,
            pricing_description='OEM calibrated OLED assembly.',
        )
        self.assertTrue(appt.reference_number.startswith('IM-REP-'))
        self.assertEqual(appt.brand_name_snapshot, 'Apple')
        self.assertEqual(appt.device_model_name_snapshot, 'iPhone 15')
        self.assertEqual(appt.repair_category_name_snapshot, 'Display Replacement')

        # Inspection-required appointment cannot have a numeric price snapshot
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RepairAppointment.objects.create(
                    customer=customer,
                    device_model=data['model'],
                    repair_category=data['cat_water'],
                    appointment_date=data['target_date'],
                    start_time=time(11, 0),
                    end_time=time(11, 30),
                    price_type=RepairAppointment.AppointmentPriceType.INSPECTION_REQUIRED,
                    quoted_price=Decimal('500.00'),
                    pricing_source=RepairAppointment.AppointmentPricingSource.CATEGORY_GENERAL,
                )

        # Deleting referenced catalogue items is protected
        with self.assertRaises(ProtectedError):
            data['model'].delete()

    def test_booking_models_registered_in_admin_and_status_workflow(self):
        expected = {
            RepairScheduleConfig: RepairScheduleConfigAdmin,
            RepairWeeklyHours: RepairWeeklyHoursAdmin,
            RepairClosedDate: RepairClosedDateAdmin,
            RepairAppointment: RepairAppointmentAdmin,
        }
        for model_cls, admin_cls in expected.items():
            self.assertIn(model_cls, admin.site._registry)
            self.assertIsInstance(admin.site._registry[model_cls], admin_cls)

        data = _setup_appointment_catalogue_and_schedule()
        customer, _ = Customer.get_or_create_for_email('adminstatus@gmail.com')
        User = get_user_model()
        admin_user = User.objects.create_superuser(
            username='appt_admin',
            email='apptadmin@isramobiles.test',
            password='unused_test_password_123',
        )

        appt = RepairAppointment.objects.create(
            customer=customer,
            device_model=data['model'],
            repair_category=data['cat_display'],
            appointment_date=data['target_date'],
            start_time=time(10, 0),
            end_time=time(10, 30),
            price_type=RepairAppointment.AppointmentPriceType.FIXED,
            quoted_price=Decimal('9499.00'),
            pricing_source=RepairAppointment.AppointmentPricingSource.MODEL_SPECIFIC,
        )
        appt_admin = RepairAppointmentAdmin(RepairAppointment, AdminSiteMock())
        self.assertFalse(appt_admin.has_add_permission(None))
        self.assertFalse(appt_admin.has_delete_permission(None, appt))

        # Pending -> Completed directly is rejected
        bad_form = RepairAppointmentAdminForm(
            data={'status': RepairAppointment.AppointmentStatus.COMPLETED},
            instance=appt,
        )
        self.assertFalse(bad_form.is_valid())

        # Valid Admin transition Pending -> Confirmed -> Completed
        confirmed = transition_appointment_status(
            appt,
            RepairAppointment.AppointmentStatus.CONFIRMED,
            actor=admin_user,
        )
        self.assertEqual(confirmed.status, RepairAppointment.AppointmentStatus.CONFIRMED)
        completed = transition_appointment_status(
            confirmed,
            RepairAppointment.AppointmentStatus.COMPLETED,
            actor=admin_user,
        )
        self.assertEqual(completed.status, RepairAppointment.AppointmentStatus.COMPLETED)

        # Completed -> Cancelled is blocked
        with self.assertRaises(ValidationError):
            transition_appointment_status(
                completed,
                RepairAppointment.AppointmentStatus.CANCELLED,
                actor=admin_user,
            )


class AdminSiteMock:
    pass


class RepairAvailabilityAndBookingAPITests(APITestCase):
    def setUp(self):
        self.ist_now_fixed = datetime(2026, 12, 30, 10, 15, tzinfo=ZoneInfo('Asia/Kolkata'))
        self.today_ist = self.ist_now_fixed.date()
        self.tomorrow_ist = self.today_ist + timedelta(days=1)

        self.fixture = _setup_appointment_catalogue_and_schedule(
            duration=30,
            capacity=2,
            target_date=self.tomorrow_ist,
        )
        # Also open today_ist for IST partial-day past-slot tests
        RepairWeeklyHours.objects.filter(weekday=self.today_ist.weekday()).update(
            is_open=True,
            opening_time=time(9, 30),
            closing_time=time(11, 30),
        )

        self.customer_a, _ = Customer.get_or_create_for_email('cust_a@gmail.com')
        self.customer_b, _ = Customer.get_or_create_for_email('cust_b@gmail.com')
        self.customer_c, _ = Customer.get_or_create_for_email('cust_c@gmail.com')

        self.availability_url = reverse('repair-availability')
        self.appointments_url = reverse('repair-appointment-list-create')

    def test_availability_rules_ist_closed_dates_past_slots_and_capacity(self):
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            # Missing or malformed date -> 400
            self.assertEqual(self.client.get(self.availability_url).status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                self.client.get(f'{self.availability_url}?date=30-12-2026').status_code,
                status.HTTP_400_BAD_REQUEST,
            )

            # Past date -> 400
            yesterday = (self.today_ist - timedelta(days=1)).isoformat()
            past_res = self.client.get(f'{self.availability_url}?date={yesterday}')
            self.assertEqual(past_res.status_code, status.HTTP_400_BAD_REQUEST)

            # Today at 10:15 IST -> 09:30 and 10:00 excluded; 10:30 and 11:00 remain
            today_res = self.client.get(f'{self.availability_url}?date={self.today_ist.isoformat()}')
            self.assertEqual(today_res.status_code, status.HTTP_200_OK)
            self.assertTrue(today_res.data['is_open'])
            self.assertEqual(today_res.data['timezone'], 'Asia/Kolkata')
            self.assertEqual(today_res.data['min_date'], self.today_ist.isoformat())
            self.assertEqual(
                today_res.data['max_date'],
                (self.today_ist + timedelta(days=30)).isoformat(),
            )
            self.assertEqual(today_res.data['booking_window_days'], 30)
            self.assertEqual(
                [s['start_time'] for s in today_res.data['slots']],
                ['10:30:00', '11:00:00'],
            )

            # Working tomorrow -> 4 slots from 10:00 to 12:00 with capacity 2
            tmrw_res = self.client.get(f'{self.availability_url}?date={self.tomorrow_ist.isoformat()}')
            self.assertEqual(tmrw_res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(tmrw_res.data['slots']), 4)
            self.assertEqual(tmrw_res.data['slots'][0]['remaining_capacity'], 2)

            # Disabled weekday (next weekday) -> is_open False, empty slots
            disabled_day = self.tomorrow_ist + timedelta(days=1)
            dis_res = self.client.get(f'{self.availability_url}?date={disabled_day.isoformat()}')
            self.assertEqual(dis_res.status_code, status.HTTP_200_OK)
            self.assertFalse(dis_res.data['is_open'])
            self.assertEqual(dis_res.data['slots'], [])

            # Closed holiday on tomorrow -> is_open False with holiday reason
            closed_holiday = RepairClosedDate.objects.create(
                date=self.tomorrow_ist,
                reason='Public Holiday',
                is_active=True,
            )
            hol_res = self.client.get(f'{self.availability_url}?date={self.tomorrow_ist.isoformat()}')
            self.assertEqual(hol_res.status_code, status.HTTP_200_OK)
            self.assertFalse(hol_res.data['is_open'])
            self.assertEqual(hol_res.data['reason'], 'Public Holiday')
            self.assertEqual(hol_res.data['slots'], [])

            closed_holiday.is_active = False
            closed_holiday.save()

    def test_booking_auth_validation_snapshot_ownership_cancellation_and_capacity(self):
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            payload = {
                'device_model_id': self.fixture['model'].id,
                'repair_category_id': self.fixture['cat_display'].id,
                'appointment_date': self.tomorrow_ist.isoformat(),
                'start_time': '10:00',
                'issue_description': 'Cracked OLED top corner.',
                'status': 'confirmed',        # client tamper attempt ignored
                'quoted_price': '100.00',     # client tamper attempt ignored
            }

            # Anonymous user blocked
            self.assertEqual(
                self.client.get(self.appointments_url).status_code,
                status.HTTP_401_UNAUTHORIZED,
            )
            self.assertEqual(
                self.client.post(self.appointments_url, payload, format='json').status_code,
                status.HTTP_401_UNAUTHORIZED,
            )

            # Customer A creates valid booking -> 201, server status=pending, price snapshot=9499.00
            self.client.force_authenticate(user=self.customer_a.user)
            res_a = self.client.post(self.appointments_url, payload, format='json')
            self.assertEqual(res_a.status_code, status.HTTP_201_CREATED, res_a.data)
            ref_a = res_a.data['reference_number']
            self.assertEqual(res_a.data['status'], RepairAppointment.AppointmentStatus.PENDING)
            self.assertEqual(res_a.data['price_type'], RepairPriceType.FIXED)
            self.assertEqual(res_a.data['quoted_price'], '9499.00')
            self.assertEqual(res_a.data['pricing_source'], 'model_specific')
            self.assertEqual(res_a.data['end_time'], '10:30:00')
            self.assertNotIn('admin_notes', res_a.data)

            # Updating catalogue price later does NOT alter Customer A's stored snapshot
            mp = self.fixture['model_price']
            mp.price = Decimal('10999.00')
            mp.save()
            detail_a = self.client.get(
                reverse('repair-appointment-detail', kwargs={'reference': ref_a})
            )
            self.assertEqual(detail_a.status_code, status.HTTP_200_OK)
            self.assertEqual(detail_a.data['quoted_price'], '9499.00')

            # Duplicate active booking by Customer A in same slot -> 409 Conflict
            dup_a = self.client.post(self.appointments_url, payload, format='json')
            self.assertEqual(dup_a.status_code, status.HTTP_409_CONFLICT)

            # Customers cannot PATCH/PUT/DELETE protected status endpoints
            self.assertEqual(
                self.client.patch(
                    reverse('repair-appointment-detail', kwargs={'reference': ref_a}),
                    {'status': 'confirmed'},
                    format='json',
                ).status_code,
                status.HTTP_405_METHOD_NOT_ALLOWED,
            )

            # Customer B cannot read or cancel Customer A's appointment -> 404
            self.client.force_authenticate(user=self.customer_b.user)
            self.assertEqual(
                self.client.get(
                    reverse('repair-appointment-detail', kwargs={'reference': ref_a})
                ).status_code,
                status.HTTP_404_NOT_FOUND,
            )
            self.assertEqual(
                self.client.post(
                    reverse('repair-appointment-cancel', kwargs={'reference': ref_a}),
                    {'reason': 'Not mine'},
                    format='json',
                ).status_code,
                status.HTTP_404_NOT_FOUND,
            )
            self.assertEqual(self.client.get(self.appointments_url).data['count'], 0)

            # Customer B takes 2nd (final) capacity spot in 10:00-10:30
            res_b = self.client.post(
                self.appointments_url,
                {
                    'device_model_slug': self.fixture['model'].slug,
                    'repair_category_slug': self.fixture['cat_water'].slug,
                    'appointment_date': self.tomorrow_ist.isoformat(),
                    'start_time': '10:00:00',
                },
                format='json',
            )
            self.assertEqual(res_b.status_code, status.HTTP_201_CREATED, res_b.data)
            self.assertIsNone(res_b.data['quoted_price'])
            self.assertEqual(res_b.data['price_type'], RepairPriceType.INSPECTION_REQUIRED)

            # Availability now shows remaining_capacity=0, is_available=False on 10:00
            avail_after = self.client.get(
                f'{self.availability_url}?date={self.tomorrow_ist.isoformat()}'
            )
            slot_10 = next(s for s in avail_after.data['slots'] if s['start_time'] == '10:00:00')
            self.assertEqual(slot_10['remaining_capacity'], 0)
            self.assertFalse(slot_10['is_available'])

            # Customer C is rejected when slot is full -> 409 Conflict
            self.client.force_authenticate(user=self.customer_c.user)
            res_c_full = self.client.post(self.appointments_url, payload, format='json')
            self.assertEqual(res_c_full.status_code, status.HTTP_409_CONFLICT)

            # Customer A cancels their booking -> frees 1 slot -> Customer C can now book!
            self.client.force_authenticate(user=self.customer_a.user)
            cancel_res = self.client.post(
                reverse('repair-appointment-cancel', kwargs={'reference': ref_a}),
                {'reason': 'Schedule changed'},
                format='json',
            )
            self.assertEqual(cancel_res.status_code, status.HTTP_200_OK)
            self.assertEqual(cancel_res.data['status'], RepairAppointment.AppointmentStatus.CANCELLED)

            # Already cancelled cannot be cancelled again -> 400
            re_cancel = self.client.post(
                reverse('repair-appointment-cancel', kwargs={'reference': ref_a}),
                {},
                format='json',
            )
            self.assertEqual(re_cancel.status_code, status.HTTP_400_BAD_REQUEST)

            self.client.force_authenticate(user=self.customer_c.user)
            res_c_ok = self.client.post(self.appointments_url, payload, format='json')
            self.assertEqual(res_c_ok.status_code, status.HTTP_201_CREATED)

            # Invalid cases rejected cleanly with 400
            invalid_payloads = [
                # Inactive model
                {**payload, 'device_model_id': self.fixture['inactive_model'].id, 'start_time': '10:30'},
                # Inactive category
                {**payload, 'repair_category_id': self.fixture['cat_inactive'].id, 'start_time': '10:30'},
                # Past date
                {**payload, 'appointment_date': (self.today_ist - timedelta(days=1)).isoformat(), 'start_time': '10:30'},
                # Past time slot on today
                {**payload, 'appointment_date': self.today_ist.isoformat(), 'start_time': '10:00'},
                # Unaligned / out of hours slot
                {**payload, 'start_time': '10:15'},
                {**payload, 'start_time': '18:00'},
                # Closed weekday
                {**payload, 'appointment_date': (self.tomorrow_ist + timedelta(days=1)).isoformat(), 'start_time': '10:00'},
            ]
            for bad in invalid_payloads:
                bad_res = self.client.post(self.appointments_url, bad, format='json')
                self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST, bad)


class ConcurrentRepairAppointmentBookingTests(APITransactionTestCase):
    def test_postgresql_concurrent_bookings_never_exceed_slot_capacity(self):
        ist_now_fixed = datetime(2026, 12, 30, 9, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
        target_date = ist_now_fixed.date() + timedelta(days=2)
        fixture = _setup_appointment_catalogue_and_schedule(
            duration=30,
            capacity=1,
            target_date=target_date,
        )

        customers = [
            Customer.get_or_create_for_email(f'concurrent_{i}@gmail.com')[0]
            for i in range(4)
        ]
        url = reverse('repair-appointment-list-create')

        def book_for_customer(idx, barrier):
            close_old_connections()
            try:
                client = self.client_class()
                client.force_authenticate(user=customers[idx].user)
                barrier.wait(timeout=10)
                response = client.post(
                    url,
                    {
                        'device_model_id': fixture['model'].id,
                        'repair_category_id': fixture['cat_display'].id,
                        'appointment_date': target_date.isoformat(),
                        'start_time': '10:00',
                    },
                    format='json',
                )
                return response.status_code, response.data
            finally:
                close_old_connections()

        # Race 1: 2 customers simultaneously racing for capacity=1 empty slot
        barrier_2 = threading.Barrier(2)
        with patch('repairs.booking_services.get_ist_now', return_value=ist_now_fixed):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(book_for_customer, i, barrier_2) for i in range(2)]
                results = [f.result() for f in futures]

        codes = sorted(code for code, _ in results)
        self.assertEqual(
            codes,
            [status.HTTP_201_CREATED, status.HTTP_409_CONFLICT],
            f'Expected strictly 1 win + 1 conflict, got: {results}',
        )
        self.assertEqual(RepairAppointment.objects.count(), 1)
        slot = RepairTimeSlot.objects.get(appointment_date=target_date, start_time=time(10, 0))
        self.assertEqual(slot.booked_count, 1)

        # Race 2: Increase capacity to 2 for another slot (10:30) and race 4 distinct customers simultaneously
        RepairScheduleConfig.objects.filter(pk=fixture['config'].pk).update(max_bookings_per_slot=2)

        def book_1030(idx, barrier):
            close_old_connections()
            try:
                client = self.client_class()
                client.force_authenticate(user=customers[idx].user)
                barrier.wait(timeout=10)
                response = client.post(
                    url,
                    {
                        'device_model_id': fixture['model'].id,
                        'repair_category_id': fixture['cat_display'].id,
                        'appointment_date': target_date.isoformat(),
                        'start_time': '10:30',
                    },
                    format='json',
                )
                return response.status_code, response.data
            finally:
                close_old_connections()

        barrier_4 = threading.Barrier(4)
        with patch('repairs.booking_services.get_ist_now', return_value=ist_now_fixed):
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(book_1030, i, barrier_4) for i in range(4)]
                results_4 = [f.result() for f in futures]

        codes_4 = sorted(code for code, _ in results_4)
        self.assertEqual(
            codes_4,
            [
                status.HTTP_201_CREATED,
                status.HTTP_201_CREATED,
                status.HTTP_409_CONFLICT,
                status.HTTP_409_CONFLICT,
            ],
            f'Expected strictly 2 wins + 2 conflicts, got: {results_4}',
        )
        slot_1030 = RepairTimeSlot.objects.get(appointment_date=target_date, start_time=time(10, 30))
        self.assertEqual(slot_1030.booked_count, 2)
        self.assertEqual(
            RepairAppointment.objects.filter(
                appointment_date=target_date,
                start_time=time(10, 30),
                status=RepairAppointment.AppointmentStatus.PENDING,
            ).count(),
            2,
        )


def _attach_admin_messages(request):
    setattr(request, 'session', {})
    messages_store = FallbackStorage(request)
    setattr(request, '_messages', messages_store)
    return request


@override_settings(
    EMAIL_OTP_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='owner@isramobiles.test, desk@isramobiles.test',
    REPAIR_STAFF_EMAIL='',
    STORE_PICKUP_LOCATION='ISRA MOBILES Repair Desk, Shop No. 12',
    STORE_PICKUP_MAP_URL='https://maps.app.goo.gl/PguY9VrjvK2APnUy8?g_st=ac',
)
class RepairNotificationAndAdminWorkflowTests(APITestCase):
    def setUp(self):
        InMemoryEmailOTPProvider.outbox.clear()
        self.ist_now_fixed = datetime(2026, 12, 30, 9, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
        self.tomorrow_ist = self.ist_now_fixed.date() + timedelta(days=1)
        self.fixture = _setup_appointment_catalogue_and_schedule(
            duration=30,
            capacity=3,
            target_date=self.tomorrow_ist,
        )
        # Add a starting_from category price so we can test disclaimer clarity cleanly
        self.cat_battery = RepairCategory.objects.create(
            name='Battery Replacement',
            slug='battery-replacement',
        )
        GeneralRepairPrice.objects.create(
            repair_category=self.cat_battery,
            device_type=DeviceType.SMARTPHONE,
            price_type=RepairPriceType.STARTING_FROM,
            price=Decimal('1999.00'),
            is_available=True,
        )

        self.customer, _ = Customer.get_or_create_for_email('repaircust@gmail.com')
        self.customer.user.first_name = 'Ayesha Khan'
        self.customer.user.save(update_fields=['first_name'])
        self.customer.mobile_number = '9876543210'
        self.customer.save(update_fields=['mobile_number'])

        User = get_user_model()
        self.staff_user = User.objects.create_superuser(
            username='repair_staff_admin',
            email='staffadmin@isramobiles.test',
            password='unused_test_password_123',
        )
        self.appointments_url = reverse('repair-appointment-list-create')

    def test_booking_creates_customer_confirmation_and_staff_alerts_without_leaking_customer_issue_to_customer(self):
        self.client.force_authenticate(user=self.customer.user)
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(
                    self.appointments_url,
                    {
                        'device_model_id': self.fixture['model'].id,
                        'repair_category_id': self.cat_battery.id,
                        'appointment_date': self.tomorrow_ist.isoformat(),
                        'start_time': '10:00',
                        'issue_description': 'Battery drops from 40% to 5% suddenly.',
                    },
                    format='json',
                )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        ref = res.data['reference_number']
        # 1 customer email + 2 configured staff recipients
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 3)

        cust_mail = InMemoryEmailOTPProvider.outbox[0]
        self.assertEqual(cust_mail['to'], 'repaircust@gmail.com')
        self.assertIn(ref, cust_mail['subject'])
        self.assertIn('Apple iPhone 15', cust_mail['text'])
        self.assertIn('Battery Replacement', cust_mail['text'])
        self.assertIn('Pending', cust_mail['text'])
        self.assertIn('Starting from Rs. 1,999', cust_mail['text'])
        self.assertIn('in-store visit at ISRA MOBILES', cust_mail['text'])
        self.assertIn('not guaranteed final repair costs', cust_mail['text'])
        self.assertIn('Shop No. 12', cust_mail['text'])
        self.assertIn('maps.app.goo.gl/PguY9VrjvK2APnUy8', cust_mail['html'])
        # Privacy: customer email omits raw issue notes
        self.assertNotIn('40% to 5%', cust_mail['text'])
        self.assertNotIn('40% to 5%', cust_mail['html'])

        staff_mails = InMemoryEmailOTPProvider.outbox[1:]
        self.assertEqual(
            [m['to'] for m in staff_mails],
            ['owner@isramobiles.test', 'desk@isramobiles.test'],
        )
        for s_mail in staff_mails:
            self.assertIn(ref, s_mail['subject'])
            self.assertIn('Ayesha Khan', s_mail['text'])
            self.assertIn('repaircust@gmail.com', s_mail['text'])
            self.assertIn('+91 9876543210', s_mail['text'])
            self.assertIn('Battery drops from 40% to 5% suddenly.', s_mail['text'])

        # REORDER / Dedicated REPAIR_STAFF_EMAIL overrides SHOP_OWNER_EMAIL cleanly
        InMemoryEmailOTPProvider.outbox.clear()
        with override_settings(REPAIR_STAFF_EMAIL='bench@isramobiles.test'):
            with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
                with self.captureOnCommitCallbacks(execute=True):
                    res2 = self.client.post(
                        self.appointments_url,
                        {
                            'device_model_id': self.fixture['model'].id,
                            'repair_category_id': self.fixture['cat_display'].id,
                            'appointment_date': self.tomorrow_ist.isoformat(),
                            'start_time': '10:30',
                        },
                        format='json',
                    )
        self.assertEqual(res2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            [m['to'] for m in InMemoryEmailOTPProvider.outbox],
            ['repaircust@gmail.com', 'bench@isramobiles.test'],
        )

    def test_missing_unverified_or_inactive_customer_email_skips_customer_mail_safely(self):
        # Mobile-only customer with an unverified User.email must NEVER receive repair emails
        mobile_cust, _ = Customer.get_or_create_for_mobile('9988001122')
        mobile_cust.user.email = 'unverified.user.field@example.com'
        mobile_cust.user.save(update_fields=['email'])

        self.client.force_authenticate(user=mobile_cust.user)
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(
                    self.appointments_url,
                    {
                        'device_model_id': self.fixture['model'].id,
                        'repair_category_id': self.fixture['cat_display'].id,
                        'appointment_date': self.tomorrow_ist.isoformat(),
                        'start_time': '10:00',
                    },
                    format='json',
                )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        recipients = [m['to'] for m in InMemoryEmailOTPProvider.outbox]
        self.assertEqual(recipients, ['owner@isramobiles.test', 'desk@isramobiles.test'])
        self.assertNotIn('unverified.user.field@example.com', recipients)

        # Inactive customer gets no status email either
        appt = RepairAppointment.objects.get(reference_number=res.data['reference_number'])
        mobile_cust.email = 'verified@gmail.com'
        mobile_cust.is_active = False
        mobile_cust.save()
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            transition_appointment_status(
                appt,
                RepairAppointment.AppointmentStatus.CONFIRMED,
                actor=self.staff_user,
            )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

    def test_status_change_notifications_privacy_dedupe_and_customer_cancellation(self):
        self.client.force_authenticate(user=self.customer.user)
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(
                    self.appointments_url,
                    {
                        'device_model_id': self.fixture['model'].id,
                        'repair_category_id': self.fixture['cat_display'].id,
                        'appointment_date': self.tomorrow_ist.isoformat(),
                        'start_time': '10:00',
                    },
                    format='json',
                )
        appt = RepairAppointment.objects.get(reference_number=res.data['reference_number'])
        appt.admin_notes = 'INTERNAL_BENCH_NOTE_DO_NOT_LEAK_789'
        appt.save(update_fields=['admin_notes'])
        InMemoryEmailOTPProvider.outbox.clear()

        # Staff confirms -> 1 customer confirmation email without admin_notes
        with self.captureOnCommitCallbacks(execute=True):
            transition_appointment_status(
                appt,
                RepairAppointment.AppointmentStatus.CONFIRMED,
                actor=self.staff_user,
            )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)
        confirm_mail = InMemoryEmailOTPProvider.outbox[0]
        self.assertIn('Confirmed', confirm_mail['subject'])
        self.assertNotIn('INTERNAL_BENCH_NOTE_DO_NOT_LEAK_789', confirm_mail['text'])
        self.assertNotIn('INTERNAL_BENCH_NOTE_DO_NOT_LEAK_789', confirm_mail['html'])

        # Repeating same status does NOT emit duplicate email or duplicate log
        with self.captureOnCommitCallbacks(execute=True):
            transition_appointment_status(
                appt,
                RepairAppointment.AppointmentStatus.CONFIRMED,
                actor=self.staff_user,
            )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)

        # Confirmed -> Completed -> 1 customer completion email
        with self.captureOnCommitCallbacks(execute=True):
            transition_appointment_status(
                appt,
                RepairAppointment.AppointmentStatus.COMPLETED,
                actor=self.staff_user,
            )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)
        self.assertIn('Completed', InMemoryEmailOTPProvider.outbox[1]['subject'])

        # Second appointment: customer-initiated cancellation via API triggers cancellation confirmation
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            with self.captureOnCommitCallbacks(execute=True):
                res2 = self.client.post(
                    self.appointments_url,
                    {
                        'device_model_id': self.fixture['model'].id,
                        'repair_category_id': self.cat_battery.id,
                        'appointment_date': self.tomorrow_ist.isoformat(),
                        'start_time': '10:30',
                    },
                    format='json',
                )
        ref2 = res2.data['reference_number']
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            cancel_res = self.client.post(
                reverse('repair-appointment-cancel', kwargs={'reference': ref2}),
                {'reason': 'Plans changed'},
                format='json',
            )
        self.assertEqual(cancel_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)
        cancel_mail = InMemoryEmailOTPProvider.outbox[0]
        self.assertIn('Cancellation Confirmed', cancel_mail['subject'])
        self.assertIn('As requested', cancel_mail['text'])
        self.assertIn('Plans changed', cancel_mail['text'])

        # Third appointment: staff no_show + inspection_required pricing text
        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            with self.captureOnCommitCallbacks(execute=True):
                res3 = self.client.post(
                    self.appointments_url,
                    {
                        'device_model_id': self.fixture['model'].id,
                        'repair_category_id': self.fixture['cat_water'].id,
                        'appointment_date': self.tomorrow_ist.isoformat(),
                        'start_time': '11:00',
                    },
                    format='json',
                )
        appt3 = RepairAppointment.objects.get(reference_number=res3.data['reference_number'])
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            transition_appointment_status(
                appt3,
                RepairAppointment.AppointmentStatus.NO_SHOW,
                actor=self.staff_user,
            )
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)
        no_show_mail = InMemoryEmailOTPProvider.outbox[0]
        self.assertIn('Missed Repair Appointment', no_show_mail['subject'])
        self.assertIn('Inspection required', no_show_mail['text'])

    def test_failed_delivery_never_rolls_back_logs_safely_and_retries_without_duplicates(self):
        self.client.force_authenticate(user=self.customer.user)
        # Simulate unexpected webhook URL error to confirm sanitized error logging & non-rollback
        with patch(
            'repairs.notifications.get_email_otp_provider',
            side_effect=RuntimeError('https://script.google.com/macros/secret_123 timeout'),
        ):
            with self.assertLogs('repairs.notifications', level='WARNING') as captured:
                with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
                    with self.captureOnCommitCallbacks(execute=True):
                        res = self.client.post(
                            self.appointments_url,
                            {
                                'device_model_id': self.fixture['model'].id,
                                'repair_category_id': self.fixture['cat_display'].id,
                                'appointment_date': self.tomorrow_ist.isoformat(),
                                'start_time': '10:00',
                            },
                            format='json',
                        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(any('Repair email notification failed' in line for line in captured.output))
        appt = RepairAppointment.objects.get(reference_number=res.data['reference_number'])
        logs = list(appt.notification_logs.order_by('id'))
        self.assertEqual(len(logs), 3)
        for log_obj in logs:
            self.assertEqual(log_obj.status, RepairNotificationLog.DeliveryStatus.FAILED)
            self.assertEqual(log_obj.attempt_count, 1)
            self.assertIn('[redacted-url]', log_obj.last_error)
            self.assertNotIn('secret_123', log_obj.last_error)

        # Now recover provider and retry via management command -> sends 3 once, retries again -> 0!
        out_buf = io.StringIO()
        call_command('retry_failed_repair_notifications', stdout=out_buf)
        self.assertIn('3 sent, 0 still failing', out_buf.getvalue())
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 3)
        for log_obj in appt.notification_logs.all():
            self.assertEqual(log_obj.status, RepairNotificationLog.DeliveryStatus.SENT)
            self.assertEqual(log_obj.attempt_count, 2)
            self.assertEqual(log_obj.last_error, '')

        # Calling retry again must produce ZERO duplicates!
        call_command('retry_failed_repair_notifications', stdout=out_buf)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 3)

    def test_admin_form_actions_and_notification_log_admin_controls(self):
        self.assertIn(RepairNotificationLog, admin.site._registry)
        log_admin = admin.site._registry[RepairNotificationLog]
        self.assertIsInstance(log_admin, RepairNotificationLogAdmin)
        self.assertFalse(log_admin.has_add_permission(None))
        self.assertFalse(log_admin.has_delete_permission(None))

        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            appt = create_repair_appointment(
                customer=self.customer,
                device_model=self.fixture['model'],
                repair_category=self.fixture['cat_display'],
                appointment_date=self.tomorrow_ist,
                start_time=time(10, 0),
            )
        form = RepairAppointmentAdminForm(instance=appt)
        choice_codes = [code for code, _ in form.fields['status'].choices]
        self.assertNotIn(RepairAppointment.AppointmentStatus.COMPLETED, choice_codes)
        self.assertIn(RepairAppointment.AppointmentStatus.CONFIRMED, choice_codes)

        # Saving only admin_notes via RepairAppointmentAdmin.save_model does NOT trigger status email
        InMemoryEmailOTPProvider.outbox.clear()
        rf = RequestFactory()
        req = _attach_admin_messages(rf.post('/admin/repairs/repairappointment/'))
        req.user = self.staff_user

        appt_admin = RepairAppointmentAdmin(RepairAppointment, AdminSiteMock())
        form_notes = RepairAppointmentAdminForm(
            data={
                'status': RepairAppointment.AppointmentStatus.PENDING,
                'cancellation_reason': '',
                'admin_notes': 'Technician desk note only.',
            },
            instance=appt,
        )
        self.assertTrue(form_notes.is_valid(), form_notes.errors)
        with self.captureOnCommitCallbacks(execute=True):
            appt_admin.save_model(req, appt, form_notes, change=True)
        appt.refresh_from_db()
        self.assertEqual(appt.admin_notes, 'Technician desk note only.')
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

        # Bulk admin actions transition cleanly and queue on-commit email
        qs = RepairAppointment.objects.filter(pk=appt.pk)
        with self.captureOnCommitCallbacks(execute=True):
            confirm_selected_appointments(appt_admin, req, qs)
        appt.refresh_from_db()
        self.assertEqual(appt.status, RepairAppointment.AppointmentStatus.CONFIRMED)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 1)

        with self.captureOnCommitCallbacks(execute=True):
            complete_selected_appointments(appt_admin, req, qs)
        appt.refresh_from_db()
        self.assertEqual(appt.status, RepairAppointment.AppointmentStatus.COMPLETED)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)

        # Bulk retry action handles empty/already-sent safely without duplicates
        retry_appointment_notifications_action(appt_admin, req, qs)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)


@override_settings(
    EMAIL_OTP_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='staff@isramobiles.test',
)
class RepairNotificationTransactionCommitTests(APITransactionTestCase):
    def setUp(self):
        InMemoryEmailOTPProvider.outbox.clear()
        self.ist_now_fixed = datetime(2026, 12, 30, 9, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
        self.tomorrow_ist = self.ist_now_fixed.date() + timedelta(days=1)
        self.fixture = _setup_appointment_catalogue_and_schedule(
            duration=30,
            capacity=2,
            target_date=self.tomorrow_ist,
        )
        self.customer, _ = Customer.get_or_create_for_email('txntest@gmail.com')

    def test_emails_wait_for_commit_run_outside_atomic_block_and_skip_on_rollback(self):
        observed_in_atomic = []
        orig_send = InMemoryEmailOTPProvider.send_email

        def spy_send(provider_self, **kwargs):
            observed_in_atomic.append(connection.in_atomic_block)
            return orig_send(provider_self, **kwargs)

        with patch.object(InMemoryEmailOTPProvider, 'send_email', new=spy_send):
            with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
                # 1. Rolled-back atomic block -> 0 emails, 0 persisted notification logs
                try:
                    with transaction.atomic():
                        create_repair_appointment(
                            customer=self.customer,
                            device_model=self.fixture['model'],
                            repair_category=self.fixture['cat_display'],
                            appointment_date=self.tomorrow_ist,
                            start_time=time(10, 0),
                        )
                        raise RuntimeError('Simulated post-booking DB failure')
                except RuntimeError:
                    pass

                self.assertEqual(RepairAppointment.objects.count(), 0)
                self.assertEqual(RepairNotificationLog.objects.count(), 0)
                self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

                # 2. Inside open atomic block -> 0 emails until commit; on commit -> outside transaction
                with transaction.atomic():
                    create_repair_appointment(
                        customer=self.customer,
                        device_model=self.fixture['model'],
                        repair_category=self.fixture['cat_display'],
                        appointment_date=self.tomorrow_ist,
                        start_time=time(10, 0),
                    )
                    self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

                self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)
                self.assertEqual(observed_in_atomic, [False, False])

    def test_provider_failure_after_commit_preserves_booking_in_postgresql(self):
        with override_settings(
            DEBUG=False,
            EMAIL_OTP_DELIVERY_BACKEND='unconfigured',
            GOOGLE_APPS_SCRIPT_OTP_URL='',
            GOOGLE_APPS_SCRIPT_OTP_SECRET='',
        ):
            self.client.force_authenticate(user=self.customer.user)
            with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
                res = self.client.post(
                    reverse('repair-appointment-list-create'),
                    {
                        'device_model_id': self.fixture['model'].id,
                        'repair_category_id': self.fixture['cat_display'].id,
                        'appointment_date': self.tomorrow_ist.isoformat(),
                        'start_time': '10:00',
                    },
                    format='json',
                )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(RepairAppointment.objects.count(), 1)
        self.assertEqual(
            RepairNotificationLog.objects.filter(
                status=RepairNotificationLog.DeliveryStatus.FAILED
            ).count(),
            2,
        )


@override_settings(
    EMAIL_OTP_DELIVERY_BACKEND='in_memory',
    SHOP_OWNER_EMAIL='staff@isramobiles.test',
)
class RepairProductionHardeningTests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.ist_now_fixed = datetime(2026, 12, 30, 9, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
        self.tomorrow_ist = self.ist_now_fixed.date() + timedelta(days=1)
        self.fixture = _setup_appointment_catalogue_and_schedule(
            duration=30,
            capacity=5,
            target_date=self.tomorrow_ist,
        )
        self.customer, _ = Customer.get_or_create_for_email('harden@gmail.com')

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def test_booking_and_cancel_endpoints_enforce_rate_limits_while_get_stays_open(self):
        self.client.force_authenticate(user=self.customer.user)
        with (
            patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed),
            patch.object(RepairAppointmentCreateRateThrottle, 'get_rate', return_value='2/hour'),
            patch.object(RepairAppointmentCancelRateThrottle, 'get_rate', return_value='1/hour'),
        ):
            r1 = self.client.post(
                reverse('repair-appointment-list-create'),
                {
                    'device_model_id': self.fixture['model'].id,
                    'repair_category_id': self.fixture['cat_display'].id,
                    'appointment_date': self.tomorrow_ist.isoformat(),
                    'start_time': '10:00',
                },
                format='json',
            )
            r2 = self.client.post(
                reverse('repair-appointment-list-create'),
                {
                    'device_model_id': self.fixture['model'].id,
                    'repair_category_id': self.fixture['cat_water'].id,
                    'appointment_date': self.tomorrow_ist.isoformat(),
                    'start_time': '10:30',
                },
                format='json',
            )
            r3 = self.client.post(
                reverse('repair-appointment-list-create'),
                {
                    'device_model_id': self.fixture['model'].id,
                    'repair_category_id': self.fixture['cat_display'].id,
                    'appointment_date': self.tomorrow_ist.isoformat(),
                    'start_time': '11:00',
                },
                format='json',
            )
            self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
            self.assertEqual(r2.status_code, status.HTTP_201_CREATED)
            self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            list_res = self.client.get(reverse('repair-appointment-list-create'))
            self.assertEqual(list_res.status_code, status.HTTP_200_OK)
            self.assertEqual(list_res.data['count'], 2)

            c1 = self.client.post(
                reverse(
                    'repair-appointment-cancel',
                    kwargs={'reference': r1.data['reference_number']},
                ),
                {'reason': 'First cancel'},
                format='json',
            )
            c2 = self.client.post(
                reverse(
                    'repair-appointment-cancel',
                    kwargs={'reference': r2.data['reference_number']},
                ),
                {'reason': 'Second cancel'},
                format='json',
            )
            self.assertEqual(c1.status_code, status.HTTP_200_OK)
            self.assertEqual(c2.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_retry_failed_repair_notifications_reclaims_stale_sending_locks(self):
        with self.captureOnCommitCallbacks(execute=True):
            with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
                appt1 = create_repair_appointment(
                    customer=self.customer,
                    device_model=self.fixture['model'],
                    repair_category=self.fixture['cat_display'],
                    appointment_date=self.tomorrow_ist,
                    start_time=time(10, 0),
                )
                appt2 = create_repair_appointment(
                    customer=self.customer,
                    device_model=self.fixture['model'],
                    repair_category=self.fixture['cat_water'],
                    appointment_date=self.tomorrow_ist,
                    start_time=time(10, 30),
                )

        InMemoryEmailOTPProvider.outbox.clear()
        logs_1 = list(appt1.notification_logs.order_by('id'))
        logs_2 = list(appt2.notification_logs.order_by('id'))

        stale_time = timezone.now() - timedelta(minutes=STALE_SENDING_LOCK_MINUTES + 5)
        fresh_time = timezone.now() - timedelta(minutes=1)

        RepairNotificationLog.objects.filter(pk=logs_1[0].pk).update(
            status=RepairNotificationLog.DeliveryStatus.FAILED,
            last_error='Transient SMTP error',
        )
        RepairNotificationLog.objects.filter(pk=logs_1[1].pk).update(
            status=RepairNotificationLog.DeliveryStatus.SENDING,
            last_attempt_at=stale_time,
        )
        RepairNotificationLog.objects.filter(pk=logs_2[0].pk).update(
            status=RepairNotificationLog.DeliveryStatus.SENDING,
            last_attempt_at=fresh_time,
        )

        outcome = retry_failed_repair_notifications(limit=50)
        self.assertEqual(outcome['checked'], 2)
        self.assertEqual(outcome['sent'], 2)
        self.assertEqual(outcome['failed'], 0)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)

        logs_1[0].refresh_from_db()
        logs_1[1].refresh_from_db()
        logs_2[0].refresh_from_db()
        self.assertEqual(logs_1[0].status, RepairNotificationLog.DeliveryStatus.SENT)
        self.assertEqual(logs_1[1].status, RepairNotificationLog.DeliveryStatus.SENT)
        self.assertEqual(logs_2[0].status, RepairNotificationLog.DeliveryStatus.SENDING)

    def test_admin_changelist_notification_badge_avoids_n_plus_one(self):
        with self.captureOnCommitCallbacks(execute=True):
            with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
                for slot_start in (time(10, 0), time(10, 30), time(11, 0), time(11, 30)):
                    create_repair_appointment(
                        customer=self.customer,
                        device_model=self.fixture['model'],
                        repair_category=self.fixture['cat_display'],
                        appointment_date=self.tomorrow_ist,
                        start_time=slot_start,
                    )

        staff_user = get_user_model().objects.create_superuser(
            username='auditadmin',
            email='auditadmin@isramobiles.test',
            password='audit-password-123',
        )
        req = RequestFactory().get('/admin/repairs/repairappointment/')
        req.user = staff_user
        appt_admin = RepairAppointmentAdmin(RepairAppointment, admin.site)

        with self.assertNumQueries(2):
            appts = list(appt_admin.get_queryset(req))

        self.assertEqual(len(appts), 4)
        with self.assertNumQueries(0):
            badges = [appt_admin.notification_delivery_badge(obj) for obj in appts]
        self.assertTrue(all('2 sent' in str(badge) for badge in badges))

    def test_preexisting_sent_repair_logs_are_never_resent_or_deleted_by_outbox_retries(self):
        from django.core.management import call_command
        from notifications.models import EmailOutbox

        with patch('repairs.booking_services.get_ist_now', return_value=self.ist_now_fixed):
            appt = create_repair_appointment(
                customer=self.customer,
                device_model=self.fixture['model'],
                repair_category=self.fixture['cat_display'],
                appointment_date=self.tomorrow_ist,
                start_time=time(10, 0),
            )

        # Simulate historical pre-Phase-2A SENT log without linked EmailOutbox row
        EmailOutbox.objects.filter(repair_appointment=appt).delete()
        RepairNotificationLog.objects.filter(appointment=appt).delete()
        legacy_sent = RepairNotificationLog.objects.create(
            appointment=appt,
            audience=RepairNotificationLog.Audience.CUSTOMER,
            event_type=RepairNotificationLog.EventType.BOOKING_CREATED,
            recipient_email='repaircust@gmail.com',
            idempotency_key=f'appt:{appt.id}:customer:booking_created',
            status=RepairNotificationLog.DeliveryStatus.SENT,
            subject='Legacy sent email',
            attempt_count=1,
            sent_at=timezone.now(),
        )
        appt.admin_notes = 'SENSITIVE_ADMIN_NOTE_DO_NOT_EMAIL'
        appt.save(update_fields=['admin_notes'])

        InMemoryEmailOTPProvider.outbox.clear()
        out = io.StringIO()
        call_command('retry_failed_emails', limit=50, stdout=out)
        call_command('retry_failed_repair_notifications', stdout=out)

        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)
        self.assertTrue(RepairNotificationLog.objects.filter(pk=legacy_sent.pk).exists())
        self.assertFalse(EmailOutbox.objects.filter(repair_log=legacy_sent).exists())
