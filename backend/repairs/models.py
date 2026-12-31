"""
ISRA MOBILES Repair Catalogue & Pricing Models.

PRICING PRIORITY SPECIFICATION (for future public catalogue / booking milestones):
1. Check for an available model-specific price (`ModelRepairPrice` where
   `is_available=True` for active `DeviceModel` and active `RepairCategory`).
2. If one exists, use it as the authoritative catalogue entry.
3. Otherwise, fall back to the matching active general repair price
   (`GeneralRepairPrice` where `is_available=True` matching `repair_category` and
   `device_model.device_type`, or category-wide `device_type=''` fallback).
4. If neither exists, do not invent or estimate a price in code or UI.
5. If the resolved pricing entry uses `price_type='inspection_required'`, clearly
   communicate that an in-store technician inspection is required (with no
   numerical amount); if `price_type='starting_from'`, clearly label it as a
   starting estimate rather than a guaranteed final price.
"""

import uuid
from decimal import Decimal
from zoneinfo import ZoneInfo
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone
from catalogue.services import generate_unique_slug
from .validators import validate_repair_image


class DeviceType(models.TextChoices):
    SMARTPHONE = 'smartphone', 'Smartphone'
    TABLET = 'tablet', 'Tablet'
    LAPTOP = 'laptop', 'Laptop'
    OTHER = 'other', 'Other'


class RepairPriceType(models.TextChoices):
    FIXED = 'fixed', 'Fixed Price'
    STARTING_FROM = 'starting_from', 'Starting From'
    INSPECTION_REQUIRED = 'inspection_required', 'Inspection Required'


class PartQuality(models.TextChoices):
    NOT_APPLICABLE = 'not_applicable', 'Not Applicable'
    ORIGINAL = 'original', 'Original'
    COMPATIBLE = 'compatible', 'Compatible'
    REFURBISHED = 'refurbished', 'Refurbished'


def _build_pricing_check_constraints(prefix):
    """Build shared database-level validation constraints for repair pricing tables."""
    return [
        models.CheckConstraint(
            condition=(
                (
                    Q(
                        price_type__in=[
                            RepairPriceType.FIXED,
                            RepairPriceType.STARTING_FROM,
                        ]
                    )
                    & Q(price__isnull=False)
                    & Q(price__gte=Decimal('0.00'))
                )
                | (
                    Q(price_type=RepairPriceType.INSPECTION_REQUIRED)
                    & Q(price__isnull=True)
                )
            ),
            name=f'{prefix}_price_matches_type',
        ),
        models.CheckConstraint(
            condition=(
                Q(estimated_duration_minutes__isnull=True)
                | Q(estimated_duration_minutes__gt=0)
            ),
            name=f'{prefix}_positive_duration',
        ),
        models.CheckConstraint(
            condition=Q(warranty_days__isnull=True) | Q(warranty_days__gte=0),
            name=f'{prefix}_non_negative_warranty',
        ),
    ]


class DeviceBrand(models.Model):
    """Manufacturer / device brand supported by ISRA MOBILES repair services."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    logo = models.ImageField(
        upload_to='repairs/brands/',
        blank=True,
        validators=[validate_repair_image],
        help_text='Optional brand logo image (JPG, PNG, or WEBP, max 2 MB).',
    )
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'name']
        verbose_name = 'Device Brand'
        verbose_name_plural = 'Device Brands'
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                name='repairs_unique_device_brand_name_ci',
            ),
            models.UniqueConstraint(
                Lower('slug'),
                name='repairs_unique_device_brand_slug_ci',
            ),
            models.CheckConstraint(
                condition=~Q(name='') & ~Q(slug=''),
                name='repairs_device_brand_non_empty',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.name = (self.name or '').strip()
        self.slug = (self.slug or '').strip()
        self.description = (self.description or '').strip()

        if not self.name:
            errors['name'] = 'Brand name is required.'
        else:
            dup_name = DeviceBrand.objects.filter(name__iexact=self.name)
            if self.pk:
                dup_name = dup_name.exclude(pk=self.pk)
            if dup_name.exists():
                errors['name'] = 'A device brand with this name already exists.'

        if self.name and not self.slug:
            self.slug = generate_unique_slug(
                DeviceBrand,
                self.name,
                exclude_pk=self.pk,
                max_length=100,
            )
        elif self.slug:
            dup_slug = DeviceBrand.objects.filter(slug__iexact=self.slug)
            if self.pk:
                dup_slug = dup_slug.exclude(pk=self.pk)
            if dup_slug.exists():
                errors['slug'] = 'A device brand with this slug already exists.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.name = (self.name or '').strip()
        self.slug = (self.slug or '').strip()
        self.description = (self.description or '').strip()
        if self.name and not self.slug:
            self.slug = generate_unique_slug(
                DeviceBrand,
                self.name,
                exclude_pk=self.pk,
                max_length=100,
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class DeviceModel(models.Model):
    """Specific device model belonging to a brand (e.g. Apple iPhone 14, Samsung Galaxy S23)."""

    brand = models.ForeignKey(
        DeviceBrand,
        on_delete=models.PROTECT,
        related_name='device_models',
    )
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    device_type = models.CharField(
        max_length=20,
        choices=DeviceType.choices,
        default=DeviceType.SMARTPHONE,
        db_index=True,
    )
    release_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text='Optional release year (e.g. 2023).',
    )
    image = models.ImageField(
        upload_to='repairs/models/',
        blank=True,
        validators=[validate_repair_image],
        help_text='Optional device photo (JPG, PNG, or WEBP, max 2 MB).',
    )
    is_active = models.BooleanField(default=True, db_index=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'brand__display_order', 'brand__name', 'name']
        verbose_name = 'Device Model'
        verbose_name_plural = 'Device Models'
        indexes = [
            models.Index(
                fields=['brand', 'is_active', 'display_order'],
                name='repairs_dm_brand_act_ord_idx',
            ),
            models.Index(
                fields=['device_type', 'is_active', 'display_order'],
                name='repairs_dm_type_act_ord_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                F('brand'),
                Lower('name'),
                name='repairs_unique_device_model_per_brand_ci',
            ),
            models.UniqueConstraint(
                Lower('slug'),
                name='repairs_unique_device_model_slug_ci',
            ),
            models.CheckConstraint(
                condition=~Q(name='') & ~Q(slug=''),
                name='repairs_device_model_non_empty',
            ),
            models.CheckConstraint(
                condition=(
                    Q(release_year__isnull=True)
                    | (Q(release_year__gte=1990) & Q(release_year__lte=2100))
                ),
                name='repairs_device_model_release_year_range',
            ),
        ]

    def _auto_slug(self):
        seed = f'{self.brand.name} {self.name}' if self.brand_id else self.name
        return generate_unique_slug(
            DeviceModel,
            seed,
            exclude_pk=self.pk,
            max_length=140,
        )

    def clean(self):
        super().clean()
        errors = {}
        self.name = (self.name or '').strip()
        self.slug = (self.slug or '').strip()

        if not self.name:
            errors['name'] = 'Model name is required.'
        elif self.brand_id:
            dup_name = DeviceModel.objects.filter(
                brand_id=self.brand_id,
                name__iexact=self.name,
            )
            if self.pk:
                dup_name = dup_name.exclude(pk=self.pk)
            if dup_name.exists():
                errors['name'] = 'This brand already has a device model with this name.'

        if self.device_type not in DeviceType.values:
            errors['device_type'] = 'Select a valid device type.'

        max_year = min(2100, timezone.now().year + 2)
        if self.release_year is not None and not (1990 <= self.release_year <= max_year):
            errors['release_year'] = (
                f'Release year must be between 1990 and {max_year}.'
            )

        if self.name and not self.slug:
            self.slug = self._auto_slug()
        elif self.slug:
            dup_slug = DeviceModel.objects.filter(slug__iexact=self.slug)
            if self.pk:
                dup_slug = dup_slug.exclude(pk=self.pk)
            if dup_slug.exists():
                errors['slug'] = 'A device model with this slug already exists.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.name = (self.name or '').strip()
        self.slug = (self.slug or '').strip()
        if self.name and not self.slug:
            self.slug = self._auto_slug()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.brand.name} {self.name}'


class RepairCategory(models.Model):
    """Type of repair service offered (e.g. Display Replacement, Battery Replacement)."""

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    description = models.TextField(blank=True)
    icon = models.CharField(
        max_length=80,
        blank=True,
        help_text='Optional icon token or CSS identifier for storefront presentation.',
    )
    image = models.ImageField(
        upload_to='repairs/categories/',
        blank=True,
        validators=[validate_repair_image],
        help_text='Optional category illustration or photo (JPG, PNG, or WEBP, max 2 MB).',
    )
    is_active = models.BooleanField(default=True, db_index=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'name']
        verbose_name = 'Repair Category'
        verbose_name_plural = 'Repair Categories'
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                name='repairs_unique_repair_category_name_ci',
            ),
            models.UniqueConstraint(
                Lower('slug'),
                name='repairs_unique_repair_category_slug_ci',
            ),
            models.CheckConstraint(
                condition=~Q(name='') & ~Q(slug=''),
                name='repairs_repair_category_non_empty',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.name = (self.name or '').strip()
        self.slug = (self.slug or '').strip()
        self.description = (self.description or '').strip()
        self.icon = (self.icon or '').strip()

        if not self.name:
            errors['name'] = 'Repair category name is required.'
        else:
            dup_name = RepairCategory.objects.filter(name__iexact=self.name)
            if self.pk:
                dup_name = dup_name.exclude(pk=self.pk)
            if dup_name.exists():
                errors['name'] = 'A repair category with this name already exists.'

        if self.name and not self.slug:
            self.slug = generate_unique_slug(
                RepairCategory,
                self.name,
                exclude_pk=self.pk,
                max_length=120,
            )
        elif self.slug:
            dup_slug = RepairCategory.objects.filter(slug__iexact=self.slug)
            if self.pk:
                dup_slug = dup_slug.exclude(pk=self.pk)
            if dup_slug.exists():
                errors['slug'] = 'A repair category with this slug already exists.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.name = (self.name or '').strip()
        self.slug = (self.slug or '').strip()
        self.description = (self.description or '').strip()
        self.icon = (self.icon or '').strip()
        if self.name and not self.slug:
            self.slug = generate_unique_slug(
                RepairCategory,
                self.name,
                exclude_pk=self.pk,
                max_length=120,
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class BaseRepairPrice(models.Model):
    """Abstract base sharing monetary, duration, warranty, and part quality rules."""

    price_type = models.CharField(
        max_length=25,
        choices=RepairPriceType.choices,
        default=RepairPriceType.STARTING_FROM,
        db_index=True,
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Required for Fixed or Starting From pricing. Leave blank when Inspection Required.',
    )
    estimated_duration_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text='Optional estimated repair duration in minutes (must be greater than 0).',
    )
    warranty_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text='Optional repair/part warranty duration in days (0 or higher). Leave blank if none.',
    )
    part_quality = models.CharField(
        max_length=20,
        choices=PartQuality.choices,
        default=PartQuality.NOT_APPLICABLE,
        blank=True,
        help_text='Component quality tier if applicable; never claim Original unless configured.',
    )
    description = models.TextField(blank=True)
    is_available = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        errors = {}
        self.description = (self.description or '').strip()
        if not self.part_quality:
            self.part_quality = PartQuality.NOT_APPLICABLE
        elif self.part_quality not in PartQuality.values:
            errors['part_quality'] = 'Select a valid part quality option.'

        if self.price_type not in RepairPriceType.values:
            errors['price_type'] = 'Select a valid price type.'
        elif self.price_type in (
            RepairPriceType.FIXED,
            RepairPriceType.STARTING_FROM,
        ):
            if self.price is None:
                errors['price'] = (
                    f'A non-negative numerical price is required for {self.get_price_type_display()}.'
                )
            elif self.price < Decimal('0.00'):
                errors['price'] = 'Repair price cannot be negative.'
        elif self.price_type == RepairPriceType.INSPECTION_REQUIRED:
            if self.price is not None:
                errors['price'] = (
                    'Leave the numerical price blank when Price Type is Inspection Required.'
                )

        if (
            self.estimated_duration_minutes is not None
            and self.estimated_duration_minutes <= 0
        ):
            errors['estimated_duration_minutes'] = (
                'Estimated duration must be greater than zero minutes.'
            )

        if self.warranty_days is not None and self.warranty_days < 0:
            errors['warranty_days'] = 'Warranty days cannot be negative.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.description = (self.description or '').strip()
        if not self.part_quality:
            self.part_quality = PartQuality.NOT_APPLICABLE
        super().save(*args, **kwargs)


class GeneralRepairPrice(BaseRepairPrice):
    """
    Fallback general / starting repair pricing by category and optional device type.

    Consulted only when no active `ModelRepairPrice` is configured for a specific device model.
    """

    repair_category = models.ForeignKey(
        RepairCategory,
        on_delete=models.PROTECT,
        related_name='general_prices',
    )
    device_type = models.CharField(
        max_length=20,
        choices=DeviceType.choices,
        blank=True,
        default='',
        db_index=True,
        help_text='Optional device type filter. Leave blank for category-wide general pricing.',
    )

    class Meta:
        ordering = ['repair_category__display_order', 'repair_category__name', 'device_type']
        verbose_name = 'General Repair Price'
        verbose_name_plural = 'General Repair Prices'
        indexes = [
            models.Index(
                fields=['repair_category', 'device_type', 'is_available'],
                name='repairs_grp_cat_type_avail_idx',
            ),
            models.Index(
                fields=['price_type', 'is_available'],
                name='repairs_grp_ptype_avail_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['repair_category', 'device_type'],
                condition=Q(is_available=True),
                name='unique_active_general_repair_price',
            ),
            models.CheckConstraint(
                condition=Q(device_type='') | Q(device_type__in=DeviceType.values),
                name='repairs_grp_valid_device_type',
            ),
            *_build_pricing_check_constraints('repairs_grp'),
        ]

    def clean(self):
        self.device_type = (self.device_type or '').strip()
        errors = {}
        try:
            super().clean()
        except ValidationError as exc:
            errors.update(exc.message_dict)

        if self.device_type and self.device_type not in DeviceType.values:
            errors['device_type'] = 'Select a valid device type or leave blank.'

        if self.is_available and self.repair_category_id:
            dup_qs = GeneralRepairPrice.objects.filter(
                repair_category_id=self.repair_category_id,
                device_type=self.device_type,
                is_available=True,
            )
            if self.pk:
                dup_qs = dup_qs.exclude(pk=self.pk)
            if dup_qs.exists():
                scope = self.get_device_type_display() if self.device_type else 'All Device Types'
                errors['repair_category'] = (
                    f'An available general repair price already exists for "{self.repair_category}" ({scope}). '
                    'Deactivate the existing entry first or edit it instead.'
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.device_type = (self.device_type or '').strip()
        super().save(*args, **kwargs)

    def __str__(self):
        scope = self.get_device_type_display() if self.device_type else 'All Devices'
        amount = (
            self.get_price_type_display()
            if self.price is None
            else f'{self.get_price_type_display()}: ₹{self.price}'
        )
        return f'{self.repair_category.name} ({scope}) — {amount}'


class ModelRepairPrice(BaseRepairPrice):
    """
    Model-specific repair price for a `(device_model, repair_category)` pair.

    Takes priority over `GeneralRepairPrice` whenever available.
    """

    device_model = models.ForeignKey(
        DeviceModel,
        on_delete=models.PROTECT,
        related_name='repair_prices',
    )
    repair_category = models.ForeignKey(
        RepairCategory,
        on_delete=models.PROTECT,
        related_name='model_prices',
    )

    class Meta:
        ordering = [
            'device_model__brand__display_order',
            'device_model__brand__name',
            'device_model__display_order',
            'device_model__name',
            'repair_category__display_order',
            'repair_category__name',
        ]
        verbose_name = 'Model Repair Price'
        verbose_name_plural = 'Model Repair Prices'
        indexes = [
            models.Index(
                fields=['device_model', 'repair_category', 'is_available'],
                name='repairs_mrp_mod_cat_avail_idx',
            ),
            models.Index(
                fields=['repair_category', 'is_available'],
                name='repairs_mrp_cat_avail_idx',
            ),
            models.Index(
                fields=['price_type', 'is_available'],
                name='repairs_mrp_ptype_avail_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['device_model', 'repair_category', 'part_quality',],
                condition=Q(is_available=True),
                name='unique_active_model_repair_price',
            ),
            *_build_pricing_check_constraints('repairs_mrp'),
        ]

    def clean(self):
        errors = {}
        try:
            super().clean()
        except ValidationError as exc:
            errors.update(exc.message_dict)

        if self.is_available and self.device_model_id and self.repair_category_id:
            dup_qs = ModelRepairPrice.objects.filter(
                device_model_id=self.device_model_id,
                repair_category_id=self.repair_category_id,
                is_available=True,
            )
            if self.pk:
                dup_qs = dup_qs.exclude(pk=self.pk)
            if dup_qs.exists():
                errors['repair_category'] = (
                    f'An available price already exists for "{self.device_model}" — '
                    f'"{self.repair_category}". Deactivate the previous price or update it instead.'
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        amount = (
            self.get_price_type_display()
            if self.price is None
            else f'{self.get_price_type_display()}: ₹{self.price}'
        )
        return f'{self.device_model} · {self.repair_category.name} — {amount}'


SHOP_TIMEZONE = ZoneInfo('Asia/Kolkata')


def generate_appointment_reference():
    date_part = timezone.now().astimezone(SHOP_TIMEZONE).strftime('%Y%m%d')
    for _ in range(10):
        candidate = f'IM-REP-{date_part}-{uuid.uuid4().hex[:6].upper()}'
        if not RepairAppointment.objects.filter(reference_number=candidate).exists():
            return candidate
    return f'IM-REP-{date_part}-{uuid.uuid4().hex[:10].upper()}'


class RepairScheduleConfig(models.Model):
    """
    Admin-configured global defaults for shop repair appointment slots.

    Do not hardcode business opening hours or capacities here; configure via Admin.
    """

    label = models.CharField(
        max_length=100,
        default='Default Repair Schedule',
        help_text='Administrative label for this schedule configuration.',
    )
    slot_duration_minutes = models.PositiveIntegerField(
        help_text='Default duration of each shop appointment slot in minutes (must be > 0).',
    )
    max_bookings_per_slot = models.PositiveIntegerField(
        help_text='Default maximum active bookings allowed per slot (must be > 0).',
    )
    booking_window_days = models.PositiveIntegerField(
        default=30,
        help_text='Maximum advance calendar days ahead customers can check or book.',
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text='Only one schedule configuration is active at a time.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', '-updated_at', '-id']
        verbose_name = 'Repair Schedule Config'
        verbose_name_plural = 'Repair Schedule Configs'
        constraints = [
            models.UniqueConstraint(
                fields=['is_active'],
                condition=Q(is_active=True),
                name='repairs_unique_active_schedule_config',
            ),
            models.CheckConstraint(
                condition=Q(slot_duration_minutes__gt=0),
                name='repairs_sched_positive_slot_duration',
            ),
            models.CheckConstraint(
                condition=Q(max_bookings_per_slot__gt=0),
                name='repairs_sched_positive_slot_capacity',
            ),
            models.CheckConstraint(
                condition=Q(booking_window_days__gt=0),
                name='repairs_sched_positive_booking_window',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.label = (self.label or '').strip() or 'Default Repair Schedule'
        if self.slot_duration_minutes is not None and self.slot_duration_minutes <= 0:
            errors['slot_duration_minutes'] = 'Slot duration must be greater than zero minutes.'
        if self.max_bookings_per_slot is not None and self.max_bookings_per_slot <= 0:
            errors['max_bookings_per_slot'] = 'Maximum bookings per slot must be at least 1.'
        if self.booking_window_days is not None and self.booking_window_days <= 0:
            errors['booking_window_days'] = 'Booking window days must be at least 1.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.label = (self.label or '').strip() or 'Default Repair Schedule'
        with transaction.atomic():
            if self.is_active:
                qs = RepairScheduleConfig.objects.filter(is_active=True)
                if self.pk:
                    qs = qs.exclude(pk=self.pk)
                qs.update(is_active=False)
            super().save(*args, **kwargs)

    def __str__(self):
        status = 'Active' if self.is_active else 'Inactive'
        return f'{self.label} ({status}: {self.slot_duration_minutes}m, cap {self.max_bookings_per_slot})'


class RepairWeeklyHours(models.Model):
    """Configurable shop working hours per weekday (Monday=0 .. Sunday=6)."""

    class Weekday(models.IntegerChoices):
        MONDAY = 0, 'Monday'
        TUESDAY = 1, 'Tuesday'
        WEDNESDAY = 2, 'Wednesday'
        THURSDAY = 3, 'Thursday'
        FRIDAY = 4, 'Friday'
        SATURDAY = 5, 'Saturday'
        SUNDAY = 6, 'Sunday'

    weekday = models.PositiveSmallIntegerField(
        choices=Weekday.choices,
        unique=True,
    )
    is_open = models.BooleanField(
        default=True,
        db_index=True,
        help_text='Uncheck to disable bookings on this weekday.',
    )
    opening_time = models.TimeField(
        null=True,
        blank=True,
        help_text='Shop opening time in Asia/Kolkata (required when open).',
    )
    closing_time = models.TimeField(
        null=True,
        blank=True,
        help_text='Shop closing time in Asia/Kolkata (required when open and after opening time).',
    )
    slot_duration_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text='Optional weekday slot duration override in minutes.',
    )
    max_bookings_per_slot = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text='Optional weekday slot capacity override.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['weekday']
        verbose_name = 'Repair Weekly Hours'
        verbose_name_plural = 'Repair Weekly Hours'
        constraints = [
            models.CheckConstraint(
                condition=Q(weekday__gte=0) & Q(weekday__lte=6),
                name='repairs_wh_valid_weekday_range',
            ),
            models.CheckConstraint(
                condition=(
                    Q(is_open=False)
                    | (
                        Q(opening_time__isnull=False)
                        & Q(closing_time__isnull=False)
                        & Q(closing_time__gt=F('opening_time'))
                    )
                ),
                name='repairs_wh_open_requires_valid_hours',
            ),
            models.CheckConstraint(
                condition=Q(slot_duration_minutes__isnull=True) | Q(slot_duration_minutes__gt=0),
                name='repairs_wh_positive_duration',
            ),
            models.CheckConstraint(
                condition=Q(max_bookings_per_slot__isnull=True) | Q(max_bookings_per_slot__gt=0),
                name='repairs_wh_positive_capacity',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.is_open:
            if self.opening_time is None:
                errors['opening_time'] = 'Opening time is required when this weekday is open.'
            if self.closing_time is None:
                errors['closing_time'] = 'Closing time is required when this weekday is open.'
            if (
                self.opening_time is not None
                and self.closing_time is not None
                and self.closing_time <= self.opening_time
            ):
                errors['closing_time'] = 'Closing time must be later than opening time.'

        if self.slot_duration_minutes is not None and self.slot_duration_minutes <= 0:
            errors['slot_duration_minutes'] = 'Slot duration must be greater than zero minutes.'
        if self.max_bookings_per_slot is not None and self.max_bookings_per_slot <= 0:
            errors['max_bookings_per_slot'] = 'Maximum bookings per slot must be at least 1.'

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        if not self.is_open:
            return f'{self.get_weekday_display()} — Closed'
        if self.opening_time and self.closing_time:
            return (
                f'{self.get_weekday_display()} — '
                f'{self.opening_time.strftime("%I:%M %p")} to {self.closing_time.strftime("%I:%M %p")}'
            )
        return self.get_weekday_display()


class RepairClosedDate(models.Model):
    """Specific holidays or closed dates overriding regular weekday hours."""

    date = models.DateField(unique=True, db_index=True)
    reason = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date']
        verbose_name = 'Repair Closed Date'
        verbose_name_plural = 'Repair Closed Dates'

    def clean(self):
        super().clean()
        self.reason = (self.reason or '').strip()

    def save(self, *args, **kwargs):
        self.reason = (self.reason or '').strip()
        super().save(*args, **kwargs)

    def __str__(self):
        state = 'Closed' if self.is_active else 'Inactive closure'
        label = f' ({self.reason})' if self.reason else ''
        return f'{self.date.isoformat()} — {state}{label}'


class RepairTimeSlot(models.Model):
    """
    PostgreSQL row-lock target per `(appointment_date, start_time)`.

    Serializes concurrent booking transactions on the same slot via `select_for_update()`,
    preventing race overbooking even when the slot initially holds 0 appointments.
    """

    appointment_date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    booked_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['appointment_date', 'start_time']
        verbose_name = 'Repair Time Slot Lock'
        verbose_name_plural = 'Repair Time Slot Locks'
        constraints = [
            models.UniqueConstraint(
                fields=['appointment_date', 'start_time'],
                name='repairs_unique_time_slot_date_start',
            ),
            models.CheckConstraint(
                condition=Q(end_time__gt=F('start_time')),
                name='repairs_slot_end_after_start',
            ),
            models.CheckConstraint(
                condition=Q(booked_count__gte=0),
                name='repairs_slot_non_negative_booked_count',
            ),
        ]

    def __str__(self):
        return (
            f'{self.appointment_date.isoformat()} '
            f'{self.start_time.strftime("%H:%M")}-{self.end_time.strftime("%H:%M")} '
            f'({self.booked_count} active)'
        )


class RepairAppointment(models.Model):
    """In-store customer repair appointment with immutable price and catalogue snapshots."""

    class AppointmentStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        CONFIRMED = 'confirmed', 'Confirmed'
        CANCELLED = 'cancelled', 'Cancelled'
        COMPLETED = 'completed', 'Completed'
        NO_SHOW = 'no_show', 'No Show'

    class AppointmentPriceType(models.TextChoices):
        FIXED = 'fixed', 'Fixed Price'
        STARTING_FROM = 'starting_from', 'Starting From'
        INSPECTION_REQUIRED = 'inspection_required', 'Inspection Required'
        NOT_CONFIGURED = 'not_configured', 'Not Configured'

    class AppointmentPricingSource(models.TextChoices):
        MODEL_SPECIFIC = 'model_specific', 'Model-Specific Price'
        DEVICE_TYPE_GENERAL = 'device_type_general', 'Device-Type General Price'
        CATEGORY_GENERAL = 'category_general', 'Category-Wide General Price'
        NONE = 'none', 'Not Configured'

    reference_number = models.CharField(
        max_length=32,
        unique=True,
        editable=False,
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.PROTECT,
        related_name='repair_appointments',
    )
    device_model = models.ForeignKey(
        DeviceModel,
        on_delete=models.PROTECT,
        related_name='appointments',
    )
    repair_category = models.ForeignKey(
        RepairCategory,
        on_delete=models.PROTECT,
        related_name='appointments',
    )
    slot = models.ForeignKey(
        RepairTimeSlot,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='appointments',
    )

    brand_name_snapshot = models.CharField(max_length=100, blank=True)
    device_model_name_snapshot = models.CharField(max_length=120, blank=True)
    repair_category_name_snapshot = models.CharField(max_length=120, blank=True)

    issue_description = models.TextField(
        max_length=1500,
        blank=True,
        help_text='Customer problem summary (do not collect device passcodes, PINs, or unlock patterns).',
    )

    appointment_date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()

    status = models.CharField(
        max_length=20,
        choices=AppointmentStatus.choices,
        default=AppointmentStatus.PENDING,
        db_index=True,
    )

    # Immutable pricing snapshot at booking time
    price_type = models.CharField(
        max_length=25,
        choices=AppointmentPriceType.choices,
    )
    quoted_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    pricing_source = models.CharField(
        max_length=30,
        choices=AppointmentPricingSource.choices,
    )
    pricing_description = models.TextField(blank=True)
    estimated_duration_minutes = models.PositiveIntegerField(null=True, blank=True)
    warranty_days = models.PositiveIntegerField(null=True, blank=True)
    part_quality = models.CharField(max_length=20, blank=True)

    cancellation_reason = models.TextField(blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cancelled_repair_appointments',
    )
    admin_notes = models.TextField(
        blank=True,
        help_text='Internal staff notes; never exposed to customer APIs.',
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Repair Appointment'
        verbose_name_plural = 'Repair Appointments'
        indexes = [
            models.Index(
                fields=['customer', 'created_at'],
                name='repairs_appt_cust_created_idx',
            ),
            models.Index(
                fields=['appointment_date', 'start_time', 'status'],
                name='repairs_appt_slot_status_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['customer', 'appointment_date', 'start_time'],
                condition=Q(status__in=['pending', 'confirmed']),
                name='repairs_unique_customer_active_slot_booking',
            ),
            models.CheckConstraint(
                condition=Q(end_time__gt=F('start_time')),
                name='repairs_appt_end_after_start',
            ),
            models.CheckConstraint(
                condition=(
                    (
                        Q(price_type__in=['fixed', 'starting_from'])
                        & Q(quoted_price__isnull=False)
                        & Q(quoted_price__gte=Decimal('0.00'))
                    )
                    | (
                        Q(price_type__in=['inspection_required', 'not_configured'])
                        & Q(quoted_price__isnull=True)
                    )
                ),
                name='repairs_appt_price_matches_type',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.issue_description = (self.issue_description or '').strip()
        self.cancellation_reason = (self.cancellation_reason or '').strip()
        self.admin_notes = (self.admin_notes or '').strip()

        if self.end_time and self.start_time and self.end_time <= self.start_time:
            errors['end_time'] = 'Appointment end time must be after start time.'

        if self.price_type in (
            self.AppointmentPriceType.FIXED,
            self.AppointmentPriceType.STARTING_FROM,
        ):
            if self.quoted_price is None:
                errors['quoted_price'] = 'Quoted price is required for fixed/starting price snapshots.'
            elif self.quoted_price < Decimal('0.00'):
                errors['quoted_price'] = 'Quoted price cannot be negative.'
        elif self.price_type in (
            self.AppointmentPriceType.INSPECTION_REQUIRED,
            self.AppointmentPriceType.NOT_CONFIGURED,
        ):
            if self.quoted_price is not None:
                errors['quoted_price'] = (
                    'Quoted price must remain blank for inspection-required or unconfigured snapshots.'
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.reference_number:
            self.reference_number = generate_appointment_reference()
        if self.device_model_id:
            if not self.brand_name_snapshot:
                self.brand_name_snapshot = self.device_model.brand.name
            if not self.device_model_name_snapshot:
                self.device_model_name_snapshot = self.device_model.name
        if self.repair_category_id and not self.repair_category_name_snapshot:
            self.repair_category_name_snapshot = self.repair_category.name
        super().save(*args, **kwargs)

    def __str__(self):
        model_label = self.device_model_name_snapshot or str(self.device_model)
        cat_label = self.repair_category_name_snapshot or str(self.repair_category)
        return f'{self.reference_number} — {model_label} · {cat_label} ({self.appointment_date})'


class RepairNotificationLog(models.Model):
    """
    Persistent delivery & idempotency log for repair appointment customer and staff emails.

    Stores delivery status, sanitized diagnostics, and unique idempotency keys so retries
    never duplicate successfully sent emails and failures never roll back bookings.
    """

    class Audience(models.TextChoices):
        CUSTOMER = 'customer', 'Customer'
        STAFF = 'staff', 'Staff'

    class EventType(models.TextChoices):
        BOOKING_CREATED = 'booking_created', 'Booking Confirmation'
        STAFF_BOOKING_ALERT = 'staff_booking_alert', 'Staff New Booking Alert'
        STATUS_CONFIRMED = 'status_confirmed', 'Appointment Confirmed'
        STATUS_COMPLETED = 'status_completed', 'Appointment Completed'
        STATUS_CANCELLED = 'status_cancelled', 'Appointment Cancelled'
        STATUS_NO_SHOW = 'status_no_show', 'Appointment No Show'

    class DeliveryStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        SENDING = 'sending', 'Sending'
        SENT = 'sent', 'Sent'
        FAILED = 'failed', 'Failed'

    appointment = models.ForeignKey(
        RepairAppointment,
        on_delete=models.CASCADE,
        related_name='notification_logs',
    )
    audience = models.CharField(
        max_length=20,
        choices=Audience.choices,
        db_index=True,
    )
    event_type = models.CharField(
        max_length=32,
        choices=EventType.choices,
        db_index=True,
    )
    recipient_email = models.EmailField(max_length=254)
    idempotency_key = models.CharField(
        max_length=180,
        unique=True,
    )
    status = models.CharField(
        max_length=20,
        choices=DeliveryStatus.choices,
        default=DeliveryStatus.PENDING,
        db_index=True,
    )
    subject = models.CharField(max_length=255, blank=True)
    context_flags = models.JSONField(default=dict, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Repair Notification Log'
        verbose_name_plural = 'Repair Notification Logs'
        indexes = [
            models.Index(
                fields=['appointment', 'created_at'],
                name='repairs_nlog_appt_created_idx',
            ),
            models.Index(
                fields=['status', 'created_at'],
                name='repairs_nlog_status_idx',
            ),
        ]

    def __str__(self):
        return (
            f'{self.appointment.reference_number} · '
            f'{self.get_event_type_display()} -> {self.recipient_email} [{self.get_status_display()}]'
        )
