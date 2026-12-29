"""
Centralized repair pricing resolution service for ISRA MOBILES.

Priority order for an active DeviceModel + active RepairCategory:
1. Priority 1 (`model_specific`): Available `ModelRepairPrice` (`is_available=True`)
   for `(device_model, repair_category)` — including `inspection_required`.
2. Priority 2 (`device_type_general`): Available `GeneralRepairPrice` (`is_available=True`)
   matching `(repair_category, device_type=device_model.device_type)`.
3. Priority 3 (`category_general`): Available `GeneralRepairPrice` (`is_available=True`)
   matching `(repair_category, device_type='')`.
4. Priority 4 (`none`): Explicit `not_configured` payload with `price=None` and `is_available=False`.
"""

from decimal import Decimal
from django.db.models import Q
from .models import (
    GeneralRepairPrice,
    ModelRepairPrice,
    PartQuality,
    RepairCategory,
    RepairPriceType,
)

PRICE_TYPE_NOT_CONFIGURED = 'not_configured'

PRICING_SOURCE_MODEL_SPECIFIC = 'model_specific'
PRICING_SOURCE_DEVICE_TYPE_GENERAL = 'device_type_general'
PRICING_SOURCE_CATEGORY_GENERAL = 'category_general'
PRICING_SOURCE_NONE = 'none'


def resolve_repair_media_url(image_field, *, request=None):
    """Safely resolve a brand, device model, or category image URL."""
    if not image_field or not getattr(image_field, 'name', ''):
        return ''
    try:
        url = image_field.url
    except Exception:
        return ''
    if not url:
        return ''
    if request is not None:
        return request.build_absolute_uri(url)
    return url


def _format_inr_amount(amount):
    quantized = Decimal(amount).quantize(Decimal('0.01'))
    if quantized == quantized.to_integral_value():
        return f'{int(quantized):,}'
    return f'{quantized:,.2f}'


def _format_price_label(price_type, price):
    if price_type == RepairPriceType.FIXED and price is not None:
        return f'₹{_format_inr_amount(price)}'
    if price_type == RepairPriceType.STARTING_FROM and price is not None:
        return f'Starting from ₹{_format_inr_amount(price)}'
    if price_type == RepairPriceType.INSPECTION_REQUIRED:
        return 'Inspection required — final price confirmed after technician check'
    return 'Price not currently available — please contact ISRA MOBILES'


def _serialize_decimal_price(price_type, price):
    if price_type not in (RepairPriceType.FIXED, RepairPriceType.STARTING_FROM):
        return None
    if price is None:
        return None
    return f'{Decimal(price).quantize(Decimal("0.01")):.2f}'


def _build_resolved_pricing_payload(
    *,
    repair_category,
    pricing_record=None,
    pricing_source=PRICING_SOURCE_NONE,
    request=None,
):
    base = {
        'repair_category_id': repair_category.id,
        'repair_category_name': repair_category.name,
        'repair_category_slug': repair_category.slug,
        'repair_category_icon': repair_category.icon or '',
        'repair_category_image_url': resolve_repair_media_url(
            repair_category.image,
            request=request,
        ),
    }

    if pricing_record is None or not getattr(pricing_record, 'is_available', False):
        return {
            **base,
            'description': repair_category.description or '',
            'price_type': PRICE_TYPE_NOT_CONFIGURED,
            'price': None,
            'price_label': _format_price_label(PRICE_TYPE_NOT_CONFIGURED, None),
            'estimated_duration_minutes': None,
            'warranty_days': None,
            'part_quality': None,
            'part_quality_display': None,
            'pricing_source': PRICING_SOURCE_NONE,
            'is_available': False,
        }

    price_type = pricing_record.price_type
    raw_quality = pricing_record.part_quality or ''
    has_configured_quality = bool(
        raw_quality and raw_quality != PartQuality.NOT_APPLICABLE
    )

    return {
        **base,
        'description': pricing_record.description or repair_category.description or '',
        'price_type': price_type,
        'price': _serialize_decimal_price(price_type, pricing_record.price),
        'price_label': _format_price_label(price_type, pricing_record.price),
        'estimated_duration_minutes': pricing_record.estimated_duration_minutes,
        'warranty_days': pricing_record.warranty_days,
        'part_quality': raw_quality if has_configured_quality else None,
        'part_quality_display': (
            pricing_record.get_part_quality_display() if has_configured_quality else None
        ),
        'pricing_source': pricing_source,
        'is_available': True,
    }


def resolve_pricing_from_candidates(
    *,
    repair_category,
    model_price=None,
    device_type_general=None,
    category_general=None,
    request=None,
):
    """Apply the 4-tier priority cascade to pre-fetched pricing candidates."""
    if model_price is not None and model_price.is_available:
        return _build_resolved_pricing_payload(
            repair_category=repair_category,
            pricing_record=model_price,
            pricing_source=PRICING_SOURCE_MODEL_SPECIFIC,
            request=request,
        )

    if device_type_general is not None and device_type_general.is_available:
        return _build_resolved_pricing_payload(
            repair_category=repair_category,
            pricing_record=device_type_general,
            pricing_source=PRICING_SOURCE_DEVICE_TYPE_GENERAL,
            request=request,
        )

    if category_general is not None and category_general.is_available:
        return _build_resolved_pricing_payload(
            repair_category=repair_category,
            pricing_record=category_general,
            pricing_source=PRICING_SOURCE_CATEGORY_GENERAL,
            request=request,
        )

    return _build_resolved_pricing_payload(
        repair_category=repair_category,
        pricing_record=None,
        pricing_source=PRICING_SOURCE_NONE,
        request=request,
    )


def resolve_repair_price_for_model(device_model, repair_category, *, request=None):
    """Resolve the authoritative repair pricing entry for one device model and category."""
    if (
        device_model is None
        or repair_category is None
        or not device_model.is_active
        or not device_model.brand.is_active
        or not repair_category.is_active
    ):
        if repair_category is not None:
            return _build_resolved_pricing_payload(
                repair_category=repair_category,
                pricing_record=None,
                pricing_source=PRICING_SOURCE_NONE,
                request=request,
            )
        return None

    model_price = (
        ModelRepairPrice.objects
        .filter(
            device_model=device_model,
            repair_category=repair_category,
            is_available=True,
        )
        .first()
    )
    if model_price is not None:
        return resolve_pricing_from_candidates(
            repair_category=repair_category,
            model_price=model_price,
            request=request,
        )

    general_rows = list(
        GeneralRepairPrice.objects
        .filter(
            repair_category=repair_category,
            is_available=True,
        )
        .filter(Q(device_type=device_model.device_type) | Q(device_type=''))
    )
    device_type_general = next(
        (r for r in general_rows if r.device_type == device_model.device_type),
        None,
    )
    category_general = next((r for r in general_rows if r.device_type == ''), None)

    return resolve_pricing_from_candidates(
        repair_category=repair_category,
        device_type_general=device_type_general,
        category_general=category_general,
        request=request,
    )


def get_resolved_services_for_model(device_model, *, request=None):
    """
    Batch-resolve pricing across all active repair categories for an active device model.

    Executes constant queries (active categories, model-specific prices, general prices)
    to avoid N+1 database queries regardless of category count.
    """
    if (
        device_model is None
        or not device_model.is_active
        or not device_model.brand.is_active
    ):
        return []

    categories = list(
        RepairCategory.objects
        .filter(is_active=True)
        .order_by('display_order', 'name')
    )
    if not categories:
        return []

    category_ids = [cat.id for cat in categories]

    model_prices_by_cat = {
        row.repair_category_id: row
        for row in ModelRepairPrice.objects.filter(
            device_model=device_model,
            repair_category_id__in=category_ids,
            is_available=True,
        )
    }

    device_type_general_by_cat = {}
    category_general_by_cat = {}
    general_rows = (
        GeneralRepairPrice.objects
        .filter(
            repair_category_id__in=category_ids,
            is_available=True,
        )
        .filter(Q(device_type=device_model.device_type) | Q(device_type=''))
    )
    for row in general_rows:
        if row.device_type == device_model.device_type:
            device_type_general_by_cat[row.repair_category_id] = row
        elif row.device_type == '':
            category_general_by_cat[row.repair_category_id] = row

    return [
        resolve_pricing_from_candidates(
            repair_category=cat,
            model_price=model_prices_by_cat.get(cat.id),
            device_type_general=device_type_general_by_cat.get(cat.id),
            category_general=category_general_by_cat.get(cat.id),
            request=request,
        )
        for cat in categories
    ]
